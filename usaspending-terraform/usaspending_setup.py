import boto3
import textwrap
import json
import time


# ------------- CONFIG (taken from your terraform.tfvars) -------------

REGION = "us-east-1"

# VPC / subnets (matching main.tf)
VPC_CIDR = "10.0.0.0/16"
PUBLIC_SUBNET_CIDR = "10.0.1.0/24"
PRIVATE_A_SUBNET_CIDR = "10.0.2.0/24"
PRIVATE_B_SUBNET_CIDR = "10.0.3.0/24"
AZ_A = "us-east-1a"
AZ_B = "us-east-1b"

# SSH access CIDR (from terraform.tfvars)
SSH_CIDR = "136.37.63.135/32"

# RDS config (from terraform.tfvars + main.tf)
DB_INSTANCE_ID = "usaspending-rds-13"
DB_NAME = "datastore_api"
DB_MASTER_USERNAME = "masteruser"
DB_MASTER_PASSWORD = "password!"  # same as your tfvars
DB_INSTANCE_CLASS = "db.m6i.xlarge"
DB_STORAGE_GB = 3500  # 3.5 TB
# Use major version 13 so RDS picks a valid 13.x in this region
DB_ENGINE_VERSION = "13"

# EC2 restore host config (from terraform.tfvars)
EC2_INSTANCE_TYPE = "t3.large"
EC2_KEY_NAME = "usaspending-key"             # existing key pair
UBUNTU_AMI_ID = "ami-0ecb62995f68bb549"     # your Ubuntu AMI

# S3 dump (from earlier discussion)
S3_BUCKET = "usa-spending-data-dump"
S3_KEY = "usa-spending/usaspending-db_20251106.zip"


# ------------- CLIENTS -------------

ec2 = boto3.client("ec2", region_name=REGION)
rds = boto3.client("rds", region_name=REGION)
iam = boto3.client("iam", region_name=REGION)


def _find_tagged_resource(describe_fn, tag_name, tag_value, id_key):
    """Helper: find first resource with tag:Name=tag_value and return its ID, or None."""
    resp = describe_fn(
        Filters=[{"Name": f"tag:{tag_name}", "Values": [tag_value]}]
    )
    items_key = next(k for k in resp.keys() if k not in ("ResponseMetadata",))
    items = resp[items_key]
    if not items:
        return None
    return items[0][id_key]


# ------------- NETWORK -------------

def create_vpc_and_network():
    # Reuse existing VPC and subnets if they already exist (idempotent)
    existing_vpc_id = _find_tagged_resource(
        ec2.describe_vpcs, "Name", "usaspending-vpc", "VpcId"
    )
    if existing_vpc_id:
        public_subnet_id = _find_tagged_resource(
            ec2.describe_subnets, "Name", "usaspending-public-a", "SubnetId"
        )
        private_a_id = _find_tagged_resource(
            ec2.describe_subnets, "Name", "usaspending-private-a", "SubnetId"
        )
        private_b_id = _find_tagged_resource(
            ec2.describe_subnets, "Name", "usaspending-private-b", "SubnetId"
        )
        if all([public_subnet_id, private_a_id, private_b_id]):
            return existing_vpc_id, public_subnet_id, private_a_id, private_b_id

    # Otherwise, create everything fresh
    vpc = ec2.create_vpc(CidrBlock=VPC_CIDR)
    vpc_id = vpc["Vpc"]["VpcId"]
    ec2.modify_vpc_attribute(VpcId=vpc_id, EnableDnsSupport={"Value": True})
    ec2.modify_vpc_attribute(VpcId=vpc_id, EnableDnsHostnames={"Value": True})
    ec2.create_tags(Resources=[vpc_id], Tags=[{"Key": "Name", "Value": "usaspending-vpc"}])

    # Internet Gateway
    igw = ec2.create_internet_gateway()
    igw_id = igw["InternetGateway"]["InternetGatewayId"]
    ec2.attach_internet_gateway(InternetGatewayId=igw_id, VpcId=vpc_id)
    ec2.create_tags(Resources=[igw_id], Tags=[{"Key": "Name", "Value": "usaspending-igw"}])

    # Public subnet (for restore host)
    pub = ec2.create_subnet(
        VpcId=vpc_id,
        CidrBlock=PUBLIC_SUBNET_CIDR,
        AvailabilityZone=AZ_A,
    )
    public_subnet_id = pub["Subnet"]["SubnetId"]
    ec2.modify_subnet_attribute(
        SubnetId=public_subnet_id,
        MapPublicIpOnLaunch={"Value": True},
    )
    ec2.create_tags(
        Resources=[public_subnet_id],
        Tags=[{"Key": "Name", "Value": "usaspending-public-a"}],
    )

    # Private subnets (for RDS)
    priv_a = ec2.create_subnet(
        VpcId=vpc_id,
        CidrBlock=PRIVATE_A_SUBNET_CIDR,
        AvailabilityZone=AZ_A,
    )
    private_a_id = priv_a["Subnet"]["SubnetId"]
    ec2.create_tags(
        Resources=[private_a_id],
        Tags=[{"Key": "Name", "Value": "usaspending-private-a"}],
    )

    priv_b = ec2.create_subnet(
        VpcId=vpc_id,
        CidrBlock=PRIVATE_B_SUBNET_CIDR,
        AvailabilityZone=AZ_B,
    )
    private_b_id = priv_b["Subnet"]["SubnetId"]
    ec2.create_tags(
        Resources=[private_b_id],
        Tags=[{"Key": "Name", "Value": "usaspending-private-b"}],
    )

    # Route table for public subnet
    rt = ec2.create_route_table(VpcId=vpc_id)
    rt_id = rt["RouteTable"]["RouteTableId"]
    ec2.create_route(
        RouteTableId=rt_id,
        DestinationCidrBlock="0.0.0.0/0",
        GatewayId=igw_id,
    )
    ec2.associate_route_table(SubnetId=public_subnet_id, RouteTableId=rt_id)
    ec2.create_tags(
        Resources=[rt_id],
        Tags=[{"Key": "Name", "Value": "usaspending-public-rt"}],
    )

    return vpc_id, public_subnet_id, private_a_id, private_b_id


# ------------- SECURITY GROUPS -------------

def create_security_groups(vpc_id):
    # Try to reuse existing SGs by Name tag
    ec2_sg_id = _find_tagged_resource(
        ec2.describe_security_groups, "Name", "usaspending-ec2-sg", "GroupId"
    )
    rds_sg_id = _find_tagged_resource(
        ec2.describe_security_groups, "Name", "usaspending-rds-sg", "GroupId"
    )

    if ec2_sg_id and rds_sg_id:
        return ec2_sg_id, rds_sg_id

    # EC2 SG
    ec2_sg = ec2.create_security_group(
        GroupName="usaspending-ec2-sg",
        Description="EC2 restore host SG",
        VpcId=vpc_id,
    )
    ec2_sg_id = ec2_sg["GroupId"]
    ec2.authorize_security_group_ingress(
        GroupId=ec2_sg_id,
        IpPermissions=[
            {
                "IpProtocol": "tcp",
                "FromPort": 22,
                "ToPort": 22,
                "IpRanges": [{"CidrIp": SSH_CIDR}],
            }
        ],
    )
    ec2.create_tags(
        Resources=[ec2_sg_id],
        Tags=[{"Key": "Name", "Value": "usaspending-ec2-sg"}],
    )

    # RDS SG (allow 5432 from EC2 SG)
    rds_sg = ec2.create_security_group(
        GroupName="usaspending-rds-sg",
        Description="RDS Postgres SG",
        VpcId=vpc_id,
    )
    rds_sg_id = rds_sg["GroupId"]
    ec2.authorize_security_group_ingress(
        GroupId=rds_sg_id,
        IpPermissions=[
            {
                "IpProtocol": "tcp",
                "FromPort": 5432,
                "ToPort": 5432,
                "UserIdGroupPairs": [{"GroupId": ec2_sg_id}],
            }
        ],
    )
    ec2.create_tags(
        Resources=[rds_sg_id],
        Tags=[{"Key": "Name", "Value": "usaspending-rds-sg"}],
    )

    return ec2_sg_id, rds_sg_id


# ------------- DB SUBNET GROUP + RDS -------------

def create_db_subnet_group(private_a_id, private_b_id):
    try:
        rds.create_db_subnet_group(
            DBSubnetGroupName="usaspending-db-subnet-group",
            DBSubnetGroupDescription="Subnet group for USAspending RDS",
            SubnetIds=[private_a_id, private_b_id],
            Tags=[{"Key": "Name", "Value": "usaspending-db-subnet-group"}],
        )
    except rds.exceptions.DBSubnetGroupAlreadyExistsFault:
        pass


def create_rds_instance(rds_sg_id):
    # Reuse existing DB instance if it already exists
    try:
        resp = rds.describe_db_instances(DBInstanceIdentifier=DB_INSTANCE_ID)
        endpoint = resp["DBInstances"][0]["Endpoint"]["Address"]
        print("RDS instance already exists. Endpoint:", endpoint)
        return endpoint
    except rds.exceptions.DBInstanceNotFoundFault:
        pass

    rds.create_db_instance(
        DBInstanceIdentifier=DB_INSTANCE_ID,
        Engine="postgres",
        EngineVersion=DB_ENGINE_VERSION,
        DBInstanceClass=DB_INSTANCE_CLASS,
        AllocatedStorage=DB_STORAGE_GB,
        MasterUsername=DB_MASTER_USERNAME,
        MasterUserPassword=DB_MASTER_PASSWORD,
        DBName=DB_NAME,
        DBSubnetGroupName="usaspending-db-subnet-group",
        VpcSecurityGroupIds=[rds_sg_id],
        PubliclyAccessible=False,
        StorageType="gp3",
        BackupRetentionPeriod=7,
        DeletionProtection=False,
        AutoMinorVersionUpgrade=True,
        MultiAZ=False,
        Tags=[{"Key": "Name", "Value": "usaspending-rds"}],
    )
    print("Creating RDS instance (this can take 10–20+ minutes)...")
    waiter = rds.get_waiter("db_instance_available")
    waiter.wait(DBInstanceIdentifier=DB_INSTANCE_ID)
    resp = rds.describe_db_instances(DBInstanceIdentifier=DB_INSTANCE_ID)
    endpoint = resp["DBInstances"][0]["Endpoint"]["Address"]
    print("RDS endpoint:", endpoint)
    return endpoint


# ------------- IAM FOR EC2 -------------

def create_iam_role_and_profile():
    assume_role = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "ec2.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }

    try:
        iam.create_role(
            RoleName="UsaspendingRestoreHostRole",
            AssumeRolePolicyDocument=json.dumps(assume_role),
            Description="Role for USAspending restore host",
        )
    except iam.exceptions.EntityAlreadyExistsException:
        pass

    iam.attach_role_policy(
        RoleName="UsaspendingRestoreHostRole",
        PolicyArn="arn:aws:iam::aws:policy/AmazonS3ReadOnlyAccess",
    )

    instance_profile_name = "UsaspendingRestoreHostInstanceProfile"

    try:
        iam.create_instance_profile(
            InstanceProfileName=instance_profile_name
        )
    except iam.exceptions.EntityAlreadyExistsException:
        pass

    try:
        iam.add_role_to_instance_profile(
            InstanceProfileName=instance_profile_name,
            RoleName="UsaspendingRestoreHostRole",
        )
    except iam.exceptions.LimitExceededException:
        # Role already attached
        pass

    # Ensure the instance profile is fully propagated and fetch its ARN
    for _ in range(10):
        try:
            resp = iam.get_instance_profile(InstanceProfileName=instance_profile_name)
            instance_profile_arn = resp["InstanceProfile"]["Arn"]
            break
        except iam.exceptions.NoSuchEntityException:
            time.sleep(3)
    else:
        raise RuntimeError(f"IAM instance profile {instance_profile_name} not found after creation")

    return instance_profile_arn


# ------------- EC2 RESTORE HOST -------------

def launch_restore_host(public_subnet_id, ec2_sg_id, rds_endpoint, instance_profile_arn):
    user_data = textwrap.dedent(
        f"""\
        #!/bin/bash
        set -euo pipefail

        apt-get update
        DEBIAN_FRONTEND=noninteractive apt-get install -y postgresql-client unzip awscli

        mkdir -p /dump/data0
        cd /dump/data0

        # Download the USAspending PostgreSQL dump from S3
        aws s3 cp s3://{S3_BUCKET}/{S3_KEY} usaspending-db_20251106.zip

        # Unzip to get the directory-format dump (pruned_data_store__api_dump)
        unzip usaspending-db_20251106.zip

        export DBUSER="{DB_MASTER_USERNAME}"
        export DBPASSWORD="{DB_MASTER_PASSWORD}"
        export DBHOST="{rds_endpoint}"
        export DBPORT="5432"
        export DBNAME="{DB_NAME}"
        export CONN="postgresql://${{DBUSER}}:${{DBPASSWORD}}@${{DBHOST}}:${{DBPORT}}"

        export DUMP_DIR="/dump/data0"
        export DUMP="${{DUMP_DIR}}/pruned_data_store__api_dump"

        # Create DB (drop if exists)
        psql "$CONN/postgres" -c "DROP DATABASE IF EXISTS $DBNAME;"
        psql "$CONN/postgres" -c "CREATE DATABASE $DBNAME;"

        # Build list of all objects EXCEPT materialized view data
        pg_restore --list "$DUMP" | sed '/MATERIALIZED VIEW DATA/d' > "${{DUMP_DIR}}/restore.list"

        # Restore all non-MV data (per USAspending docs / pg_restore docs)
        pg_restore \\
          --format=directory \\
          --jobs=16 \\
          --dbname="$CONN/$DBNAME" \\
          --verbose \\
          --exit-on-error \\
          --no-owner \\
          --use-list="${{DUMP_DIR}}/restore.list" \\
          "$DUMP"

        # Analyze after base tables loaded
        psql "$CONN/$DBNAME" -c "ANALYZE VERBOSE;"

        # OPTIONAL: restore materialized view data later (Phase 2)
        # pg_restore --list "$DUMP" | grep "MATERIALIZED VIEW DATA" > "${{DUMP_DIR}}/refresh.list"
        # pg_restore \\
        #   --format=directory \\
        #   --jobs=16 \\
        #   --dbname="$CONN/$DBNAME" \\
        #   --verbose \\
        #   --exit-on-error \\
        #   --no-owner \\
        #   --use-list="${{DUMP_DIR}}/refresh.list" \\
        #   "$DUMP"

        # Logs in /var/log/cloud-init-output.log
        """
    )

    resp = ec2.run_instances(
        ImageId=UBUNTU_AMI_ID,
        InstanceType=EC2_INSTANCE_TYPE,
        MinCount=1,
        MaxCount=1,
        KeyName=EC2_KEY_NAME,
        NetworkInterfaces=[
            {
                "DeviceIndex": 0,
                "SubnetId": public_subnet_id,
                "Groups": [ec2_sg_id],
                "AssociatePublicIpAddress": True,
            }
        ],
        IamInstanceProfile={"Arn": instance_profile_arn},
        UserData=user_data,
        TagSpecifications=[
            {
                "ResourceType": "instance",
                "Tags": [{"Key": "Name", "Value": "usaspending-restore-host"}],
            }
        ],
    )

    inst_id = resp["Instances"][0]["InstanceId"]
    print("Launched EC2 restore host:", inst_id)
    return inst_id


def main():
    print("Creating VPC, subnets, and route table...")
    vpc_id, public_subnet_id, private_a_id, private_b_id = create_vpc_and_network()
    print("VPC ID:", vpc_id)

    print("Creating security groups...")
    ec2_sg_id, rds_sg_id = create_security_groups(vpc_id)
    print("EC2 SG:", ec2_sg_id, "RDS SG:", rds_sg_id)

    print("Creating DB subnet group and RDS instance...")
    create_db_subnet_group(private_a_id, private_b_id)
    rds_endpoint = create_rds_instance(rds_sg_id)

    print("Creating IAM role and instance profile for restore host...")
    instance_profile_name = create_iam_role_and_profile()

    print("Launching EC2 restore host...")
    inst_id = launch_restore_host(public_subnet_id, ec2_sg_id, rds_endpoint, instance_profile_name)

    print("Done.")
    print("RDS endpoint:", rds_endpoint)
    print("EC2 instance id:", inst_id)
    print("Once the instance is up, SSH in and run:")
    print("  sudo tail -f /var/log/cloud-init-output.log")


if __name__ == "__main__":
    main()


