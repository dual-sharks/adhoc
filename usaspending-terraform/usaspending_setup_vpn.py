import boto3
import textwrap
import json


# ------------- CONFIG -------------

REGION = "us-east-1"

# VPC used by your existing AWS Client VPN endpoint
VPC_ID = "vpc-071c327a082a8cb79"
VPC_CIDR = "10.2.0.0/16"

# Subnets in that VPC (from your describe-subnets output)
# We'll use these two for the RDS subnet group (different AZs)
RDS_SUBNET_A_ID = "subnet-061f1521568eaf5e2"  # 10.2.0.0/24, us-east-1a
RDS_SUBNET_B_ID = "subnet-0c5a45f1d01569b71"  # 10.2.1.0/24, us-east-1b

# And reuse RDS_SUBNET_A_ID for the EC2 restore/bastion host
EC2_SUBNET_ID = RDS_SUBNET_A_ID

# SSH ingress CIDR for the bastion (edit this to your office/VPN egress or your IP/32)
SSH_CIDR = "52.71.79.0/32"

# RDS config
DB_INSTANCE_ID = "usaspending-rds-13-vpn"
DB_NAME = "datastore_api"
DB_MASTER_USERNAME = "masteruser"
DB_MASTER_PASSWORD = "password!"  # change to something strong
DB_INSTANCE_CLASS = "db.m6i.xlarge"
DB_STORAGE_GB = 3500  # 3.5 TB, adjust if you want smaller
DB_ENGINE_VERSION = "13"

# EC2 restore/bastion config (reuse your existing values)
EC2_INSTANCE_TYPE = "t3.large"
EC2_KEY_NAME = "usaspending-key"             # existing key pair
UBUNTU_AMI_ID = "ami-0ecb62995f68bb549"     # Ubuntu 22.04 in us-east-1

# IAM instance profile already created earlier
INSTANCE_PROFILE_NAME = "UsaspendingRestoreHostInstanceProfile"

# S3 subset dump
S3_BUCKET = "usa-spending-data-dump"
S3_KEY = "usa-spending/usaspending-db-subset_20251106.zip"


# ------------- CLIENTS -------------

session = boto3.Session(region_name=REGION)
ec2 = session.client("ec2")
rds = session.client("rds")


def _find_sg_by_name(name: str):
    resp = ec2.describe_security_groups(
        Filters=[{"Name": "group-name", "Values": [name]}, {"Name": "vpc-id", "Values": [VPC_ID]}]
    )
    sgs = resp.get("SecurityGroups", [])
    return sgs[0]["GroupId"] if sgs else None


def ensure_security_groups():
    # EC2 SG
    ec2_sg_name = "usaspending-vpn-ec2-sg"
    ec2_sg_id = _find_sg_by_name(ec2_sg_name)
    if ec2_sg_id:
        print(f"Reusing EC2 SG: {ec2_sg_id}")
    else:
        print("Creating EC2 SG...")
        resp = ec2.create_security_group(
            GroupName=ec2_sg_name,
            Description="EC2 restore/bastion SG for usaspending in VPN VPC",
            VpcId=VPC_ID,
        )
        ec2_sg_id = resp["GroupId"]
        # SSH from your CIDR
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
        print(f"Created EC2 SG: {ec2_sg_id}")

    # RDS SG
    rds_sg_name = "usaspending-vpn-rds-sg"
    rds_sg_id = _find_sg_by_name(rds_sg_name)
    if rds_sg_id:
        print(f"Reusing RDS SG: {rds_sg_id}")
    else:
        print("Creating RDS SG...")
        resp = ec2.create_security_group(
            GroupName=rds_sg_name,
            Description="RDS SG for usaspending in VPN VPC",
            VpcId=VPC_ID,
        )
        rds_sg_id = resp["GroupId"]
        # Allow Postgres from the VPC CIDR (reachable via Client VPN) and from EC2 SG
        ec2.authorize_security_group_ingress(
            GroupId=rds_sg_id,
            IpPermissions=[
                {
                    "IpProtocol": "tcp",
                    "FromPort": 5432,
                    "ToPort": 5432,
                    "IpRanges": [{"CidrIp": VPC_CIDR}],
                }
            ],
        )
        print(f"Created RDS SG: {rds_sg_id}")

    return ec2_sg_id, rds_sg_id


def ensure_db_subnet_group():
    name = "usaspending-vpn-db-subnet-group"
    try:
        rds.describe_db_subnet_groups(DBSubnetGroupName=name)
        print(f"Reusing DB subnet group: {name}")
        return name
    except rds.exceptions.DBSubnetGroupNotFoundFault:
        pass

    print("Creating DB subnet group...")
    rds.create_db_subnet_group(
        DBSubnetGroupName=name,
        DBSubnetGroupDescription="Subnet group for USAspending RDS in VPN VPC",
        SubnetIds=[RDS_SUBNET_A_ID, RDS_SUBNET_B_ID],
        Tags=[{"Key": "Name", "Value": name}],
    )
    return name


def ensure_rds_instance(db_subnet_group_name, rds_sg_id):
    try:
        resp = rds.describe_db_instances(DBInstanceIdentifier=DB_INSTANCE_ID)
        endpoint = resp["DBInstances"][0]["Endpoint"]["Address"]
        print(f"RDS instance already exists: {DB_INSTANCE_ID}, endpoint={endpoint}")
        return endpoint
    except rds.exceptions.DBInstanceNotFoundFault:
        pass

    print("Creating RDS instance in VPN VPC...")
    rds.create_db_instance(
        DBInstanceIdentifier=DB_INSTANCE_ID,
        Engine="postgres",
        EngineVersion=DB_ENGINE_VERSION,
        DBInstanceClass=DB_INSTANCE_CLASS,
        AllocatedStorage=DB_STORAGE_GB,
        MasterUsername=DB_MASTER_USERNAME,
        MasterUserPassword=DB_MASTER_PASSWORD,
        DBName=DB_NAME,
        DBSubnetGroupName=db_subnet_group_name,
        VpcSecurityGroupIds=[rds_sg_id],
        PubliclyAccessible=False,
        StorageType="gp3",
        BackupRetentionPeriod=7,
        DeletionProtection=False,
        AutoMinorVersionUpgrade=True,
        MultiAZ=False,
        Tags=[{"Key": "Name", "Value": "usaspending-rds-vpn"}],
    )

    print("Waiting for RDS instance to become available (this can take a while)...")
    waiter = rds.get_waiter("db_instance_available")
    waiter.wait(DBInstanceIdentifier=DB_INSTANCE_ID)

    resp = rds.describe_db_instances(DBInstanceIdentifier=DB_INSTANCE_ID)
    endpoint = resp["DBInstances"][0]["Endpoint"]["Address"]
    print("RDS endpoint:", endpoint)
    return endpoint


def launch_restore_host(ec2_sg_id, rds_endpoint):
    user_data = textwrap.dedent(
        f"""\
        #!/bin/bash
        set -euo pipefail

        apt-get update
        DEBIAN_FRONTEND=noninteractive apt-get install -y unzip postgresql-client awscli

        mkdir -p /dump/data0
        cd /dump/data0

        # Download the USAspending subset PostgreSQL dump from S3
        aws s3 cp s3://{S3_BUCKET}/{S3_KEY} usaspending-db-subset_20251106.zip

        unzip usaspending-db-subset_20251106.zip

        export DBUSER="{DB_MASTER_USERNAME}"
        export DBPASSWORD="{DB_MASTER_PASSWORD}"
        export DBHOST="{rds_endpoint}"
        export DBPORT="5432"
        export DBNAME="{DB_NAME}"
        export CONN="postgresql://${{DBUSER}}:${{DBPASSWORD}}@${{DBHOST}}:${{DBPORT}}"

        export DUMP_DIR="/dump/data0"
        export DUMP="${{DUMP_DIR}}/pruned_data_store_api_dump"

        # Drop/create DB in the new RDS
        psql "$CONN/postgres" -c "DROP DATABASE IF EXISTS $DBNAME;"
        psql "$CONN/postgres" -c "CREATE DATABASE $DBNAME;"

        # Restore base data (no MATERIALIZED VIEW DATA in the first pass)
        pg_restore --list "$DUMP" | sed '/MATERIALIZED VIEW DATA/d' > "${{DUMP_DIR}}/restore.list"

        pg_restore \\
          --format=directory \\
          --jobs=16 \\
          --dbname="$CONN/$DBNAME" \\
          --verbose \\
          --exit-on-error \\
          --no-owner \\
          --use-list="${{DUMP_DIR}}/restore.list" \\
          "$DUMP"

        # Hydrate materialized views as a second pass
        pg_restore --list "$DUMP" | grep "MATERIALIZED VIEW DATA" > "${{DUMP_DIR}}/refresh.list"

        pg_restore \\
          --format=directory \\
          --jobs=16 \\
          --dbname="$CONN/$DBNAME" \\
          --verbose \\
          --exit-on-error \\
          --no-owner \\
          --use-list="${{DUMP_DIR}}/refresh.list" \\
          "$DUMP"

        # Analyze
        psql "$CONN/$DBNAME" -c "ANALYZE VERBOSE;"

        echo "Restore into VPN VPC RDS completed."
        """
    )

    print("Launching EC2 restore/bastion host in VPN VPC...")
    resp = ec2.run_instances(
        ImageId=UBUNTU_AMI_ID,
        InstanceType=EC2_INSTANCE_TYPE,
        MinCount=1,
        MaxCount=1,
        KeyName=EC2_KEY_NAME,
        NetworkInterfaces=[
            {
                "DeviceIndex": 0,
                "SubnetId": EC2_SUBNET_ID,
                "Groups": [ec2_sg_id],
                "AssociatePublicIpAddress": True,
            }
        ],
        IamInstanceProfile={"Name": INSTANCE_PROFILE_NAME},
        BlockDeviceMappings=[
            {
                "DeviceName": "/dev/sda1",
                "Ebs": {
                    "VolumeSize": 400,  # 400 GB root volume for the subset dump
                    "VolumeType": "gp3",
                    "DeleteOnTermination": True,
                },
            }
        ],
        UserData=user_data,
        TagSpecifications=[
            {
                "ResourceType": "instance",
                "Tags": [{"Key": "Name", "Value": "usaspending-restore-host-vpn"}],
            }
        ],
    )

    instance_id = resp["Instances"][0]["InstanceId"]
    print("Launched restore/bastion EC2:", instance_id)
    return instance_id


def main():
    print("Ensuring security groups exist in VPN VPC...")
    ec2_sg_id, rds_sg_id = ensure_security_groups()

    print("Ensuring DB subnet group exists...")
    db_subnet_group_name = ensure_db_subnet_group()

    print("Ensuring RDS instance exists in VPN VPC...")
    endpoint = ensure_rds_instance(db_subnet_group_name, rds_sg_id)

    print("Launching restore/bastion EC2 and kicking off restore...")
    inst_id = launch_restore_host(ec2_sg_id, endpoint)

    print("Done.")
    print("New RDS endpoint:", endpoint)
    print("New restore/bastion EC2 instance id:", inst_id)
    print("Once the instance is running, you can SSH in via Client VPN and tail /var/log/cloud-init-output.log.")


if __name__ == "__main__":
    main()







