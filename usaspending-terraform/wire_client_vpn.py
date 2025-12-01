import boto3


REGION = "us-east-1"

# From your AWS CLI output
CLIENT_VPN_ENDPOINT_ID = "cvpn-endpoint-00fd2633b9574bca6"

# From the VPC we created (10.0.0.0/16) and the RDS subnet we saw in the DB subnet group
TARGET_VPC_CIDR = "10.0.0.0/16"
TARGET_SUBNET_ID = "subnet-040be88601dcfb98d"  # private subnet in us-east-1a


def main():
    ec2 = boto3.client("ec2", region_name=REGION)

    # 1) Associate the Client VPN with the target subnet (if not already)
    print(f"Associating Client VPN {CLIENT_VPN_ENDPOINT_ID} with subnet {TARGET_SUBNET_ID}...")
    ec2.associate_client_vpn_target_network(
        ClientVpnEndpointId=CLIENT_VPN_ENDPOINT_ID,
        SubnetId=TARGET_SUBNET_ID,
    )

    # 2) Add a route for the VPC CIDR so VPN clients can reach RDS and other resources
    print(f"Creating route {TARGET_VPC_CIDR} via subnet {TARGET_SUBNET_ID} for Client VPN...")
    ec2.create_client_vpn_route(
        ClientVpnEndpointId=CLIENT_VPN_ENDPOINT_ID,
        DestinationCidrBlock=TARGET_VPC_CIDR,
        TargetVpcSubnetId=TARGET_SUBNET_ID,
        Description="Route from Client VPN to usaspending-vpc",
    )

    print("Done. Reconnect your Client VPN; traffic to 10.0.0.0/16 should now route into the VPC.")


if __name__ == "__main__":
    main()







