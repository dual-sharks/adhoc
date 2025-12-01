import boto3
import textwrap


REGION = "us-east-1"

# These match what we've already created with Terraform / usaspending_setup.py
VPC_NAME = "usaspending-vpc"
PUBLIC_SUBNET_NAME = "usaspending-public-a"
EC2_SG_NAME = "usaspending-ec2-sg"
INSTANCE_PROFILE_NAME = "UsaspendingRestoreHostInstanceProfile"

# Reuse your existing key and AMI
EC2_KEY_NAME = "usaspending-key"
UBUNTU_AMI_ID = "ami-0ecb62995f68bb549"  # Ubuntu 22.04 in us-east-1
INSTANCE_TYPE = "t3.large"


def _find_by_name_tag(describe_fn, name_value, id_key):
    """Generic helper to find a resource by tag:Name."""
    resp = describe_fn(
        Filters=[{"Name": "tag:Name", "Values": [name_value]}]
    )
    items_key = next(k for k in resp.keys() if k not in ("ResponseMetadata",))
    items = resp[items_key]
    if not items:
        raise RuntimeError(f"No resource with tag Name={name_value} found")
    return items[0][id_key]


def main():
    session = boto3.Session()  # pick up AWS_PROFILE / default creds
    ec2 = session.client("ec2", region_name=REGION)

    # Look up existing VPC, subnet, and SG by Name tag
    vpc_id = _find_by_name_tag(ec2.describe_vpcs, VPC_NAME, "VpcId")
    public_subnet_id = _find_by_name_tag(
        ec2.describe_subnets, PUBLIC_SUBNET_NAME, "SubnetId"
    )
    ec2_sg_id = _find_by_name_tag(
        ec2.describe_security_groups, EC2_SG_NAME, "GroupId"
    )

    print(f"Using VPC {vpc_id}, subnet {public_subnet_id}, SG {ec2_sg_id}")

    # Launch a new restore host instance
    user_data = textwrap.dedent(
        """\
        #!/bin/bash
        set -euo pipefail

        apt-get update
        DEBIAN_FRONTEND=noninteractive apt-get install -y unzip postgresql-client awscli

        mkdir -p /dump/data0
        cd /dump/data0

        # Note: we are not auto-restoring here; you'll run aws s3 cp + pg_restore manually.
        echo "Restore host is up. SSH in and run the restore commands."
        """
    )

    resp = ec2.run_instances(
        ImageId=UBUNTU_AMI_ID,
        InstanceType=INSTANCE_TYPE,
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
        IamInstanceProfile={"Name": INSTANCE_PROFILE_NAME},
        BlockDeviceMappings=[
            {
                "DeviceName": "/dev/sda1",
                "Ebs": {
                    "VolumeSize": 200,  # 200 GB root volume
                    "VolumeType": "gp3",
                    "DeleteOnTermination": True,
                },
            }
        ],
        UserData=user_data,
        TagSpecifications=[
            {
                "ResourceType": "instance",
                "Tags": [{"Key": "Name", "Value": "usaspending-restore-host"}],
            }
        ],
    )

    instance = resp["Instances"][0]
    instance_id = instance["InstanceId"]
    public_ip = instance.get("PublicIpAddress")

    print(f"Launched restore host EC2: {instance_id}")
    if public_ip:
        print(f"Public IP: {public_ip}")
    else:
        print("Public IP will appear once the instance is running.")


if __name__ == "__main__":
    main()


