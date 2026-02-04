#! /usr/bin/python -tt

""" Create Azure resources for RHUI """

import os
import argparse
import time
import logging
import sys
import random
import string
import json
import re

import yaml
from azure.identity import DefaultAzureCredential
from azure.mgmt.resource import ResourceManagementClient
from azure.mgmt.network import NetworkManagementClient
from azure.core.exceptions import HttpResponseError

# Mapping of Azure VM sizes. You can adjust these as needed.
# General purpose sizes for x86_64 and Arm64.
instance_types = {"x86_64": "Standard_D4s_v3", "arm64": "Standard_D4ps_v5"}

# Azure Marketplace RHEL Image URNs (Publisher:Offer:Sku:Version)
# Using 'latest' for the version is generally recommended.
rhel_images = {
    "RHEL7": "RedHat:RHEL:7-LVM:latest",
    "RHEL8": "RedHat:RHEL:8-LVM:latest",
    "RHEL9": "RedHat:RHEL:9-LVM:latest",
    # Note: RHEL 10 is not on Azure Marketplace as of this writing. Placeholder.
    "RHEL10": "RedHat:RHEL:9-LVM:latest",
}
# RHEL 6 is not available on the Azure Marketplace.

argparser = argparse.ArgumentParser(description='Create Azure resources for RHUI 4')

# --- Argument Parsing (adapted for Azure) ---
argparser.add_argument('--name', help='Common name for resources', default='rhui')
argparser.add_argument('--subscription-id', help='Azure Subscription ID', required=True)
argparser.add_argument('--resource-group', help='Azure Resource Group name', required=True)
argparser.add_argument('--location', help='Azure location (e.g., eastus)', default='eastus')

argparser.add_argument('--cli7', help='Number of RHEL7 clients', type=int, default=0)
argparser.add_argument('--cli8', help='Number of RHEL8 clients', type=int, default=0)
argparser.add_argument('--cli9', help='Number of RHEL9 clients', type=int, default=0)
# RHEL 6 and 10 are omitted as they are not readily available in Azure Marketplace

argparser.add_argument('--cli-all', help='Launch one client per available RHEL version', action='store_true', default=False)
argparser.add_argument('--cli-only', help='Launch only client machines', action='store_true', default=False)
argparser.add_argument('--cds', help='Number of CDS instances', type=int, default=1)
argparser.add_argument('--cds-diversity', help='Use newer RHEL major versions if using multiple CDS nodes', action='store_true', default=False)
argparser.add_argument('--dns', help='Deploy a DNS server', action='store_true', default=False)
argparser.add_argument('--nfs', help='Deploy an NFS server', action='store_true', default=False)
argparser.add_argument('--haproxy', help='Number of HAProxies', type=int, default=1)
argparser.add_argument('--test', help='Deploy a test machine with RHEL 8', action='store_true', default=False)
argparser.add_argument('--ssh-key-value', help='Public SSH key value for VM access', required=True)
argparser.add_argument('--ssh-key-path', help='Path to the private SSH key for the inventory file')

argparser.add_argument('--debug', action='store_true', default=False, help='Debug mode')
argparser.add_argument('--dry-run', action='store_true', default=False, help='Only print the ARM template and what would be done')
argparser.add_argument('--timeout', type=int, default=30, help='Deployment timeout (in minutes)')

args = argparser.parse_args()

# --- Main Script Logic ---

if args.debug:
    loglevel = logging.DEBUG
else:
    loglevel = logging.INFO

logging.basicConfig(level=loglevel, format='%(asctime)s %(levelname)s %(message)s', datefmt='%m/%d/%Y %I:%M:%S %p')

if args.cli_all:
    args.cli7 = args.cli7 or 1
    args.cli8 = args.cli8 or 1
    args.cli9 = args.cli9 or 1

if args.cli_only:
    args.cds = args.haproxy = 0

def create_vm_resources(name, role, os_version, location, add_data_disk=False):
    """Helper function to generate resources for a single VM."""
    vm_resources = []
    dependencies = [f"[resourceId('Microsoft.Network/virtualNetworks', '{args.name}-vnet')]", f"[resourceId('Microsoft.Network/networkSecurityGroups', '{args.name}-nsg')]"]

    # 1. Public IP Address
    ip_name = f"{name}-pip"
    vm_resources.append({
        "type": "Microsoft.Network/publicIPAddresses",
        "apiVersion": "2020-11-01",
        "name": ip_name,
        "location": location,
        "sku": {"name": "Standard"},
        "properties": {
            "publicIPAllocationMethod": "Static",
            "dnsSettings": {"domainNameLabel": name.lower()}
        }
    })

    # 2. Network Interface (NIC)
    nic_name = f"{name}-nic"
    vm_resources.append({
        "type": "Microsoft.Network/networkInterfaces",
        "apiVersion": "2020-11-01",
        "name": nic_name,
        "location": location,
        "dependsOn": [
            f"[resourceId('Microsoft.Network/publicIPAddresses', '{ip_name}')]",
            f"[resourceId('Microsoft.Network/virtualNetworks', '{args.name}-vnet')]"
        ],
        "properties": {
            "ipConfigurations": [{
                "name": "ipconfig1",
                "properties": {
                    "subnet": {"id": f"[resourceId('Microsoft.Network/virtualNetworks/subnets', '{args.name}-vnet', '{args.name}-subnet')]"},
                    "publicIPAddress": {"id": f"[resourceId('Microsoft.Network/publicIPAddresses', '{ip_name}')]"}
                }
            }],
            "networkSecurityGroup": {"id": f"[resourceId('Microsoft.Network/networkSecurityGroups', '{args.name}-nsg')]"}
        }
    })
    dependencies.append(f"[resourceId('Microsoft.Network/networkInterfaces', '{nic_name}')]")

    # 3. Virtual Machine
    image_reference = rhel_images[os_version]
    vm_size = instance_types["x86_64"] # Assuming x86_64 for simplicity; can be extended

    vm_properties = {
        "hardwareProfile": {"vmSize": vm_size},
        "osProfile": {
            "computerName": name,
            "adminUsername": "azureuser",
            "linuxConfiguration": {
                "disablePasswordAuthentication": True,
                "ssh": {
                    "publicKeys": [{
                        "path": "/home/azureuser/.ssh/authorized_keys",
                        "keyData": args.ssh_key_value
                    }]
                }
            }
        },
        "storageProfile": {
            "imageReference": {
                "publisher": image_reference.split(':')[0],
                "offer": image_reference.split(':')[1],
                "sku": image_reference.split(':')[2],
                "version": image_reference.split(':')[3]
            },
            "osDisk": {
                "createOption": "FromImage",
                "managedDisk": {"storageAccountType": "Premium_LRS"}
            },
            "dataDisks": []
        },
        "networkProfile": {
            "networkInterfaces": [{"id": f"[resourceId('Microsoft.Network/networkInterfaces', '{nic_name}')]"}]
        }
    }

    if add_data_disk:
        vm_properties["storageProfile"]["dataDisks"].append({
            "lun": 0,
            "diskSizeGB": 100,
            "createOption": "Empty"
        })
        
    vm_resources.append({
        "type": "Microsoft.Compute/virtualMachines",
        "apiVersion": "2021-07-01",
        "name": name,
        "location": location,
        "dependsOn": dependencies,
        "properties": vm_properties,
        "tags": {"Role": role}
    })
    
    return vm_resources

def main():
    """Main function to generate and deploy the ARM template."""
    admin_user = os.getlogin()
    deployment_name = f"{args.name}-deployment-{''.join(random.choice(string.ascii_lowercase) for _ in range(10))}"
    
    # --- ARM Template Generation ---
    arm_template = {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0",
        "resources": []
    }

    # Base Networking
    arm_template["resources"].extend([
        {
            "type": "Microsoft.Network/virtualNetworks",
            "apiVersion": "2020-11-01",
            "name": f"{args.name}-vnet",
            "location": args.location,
            "properties": {
                "addressSpace": {"addressPrefixes": ["10.0.0.0/16"]},
                "subnets": [{
                    "name": f"{args.name}-subnet",
                    "properties": {"addressPrefix": "10.0.0.0/24"}
                }]
            }
        },
        {
            "type": "Microsoft.Network/networkSecurityGroups",
            "apiVersion": "2020-11-01",
            "name": f"{args.name}-nsg",
            "location": args.location,
            "properties": {
                "securityRules": [
                    {"name": "SSH", "properties": {"protocol": "Tcp", "sourcePortRange": "*", "destinationPortRange": "22", "sourceAddressPrefix": "*", "destinationAddressPrefix": "*", "access": "Allow", "priority": 100, "direction": "Inbound"}},
                    {"name": "HTTP", "properties": {"protocol": "Tcp", "sourcePortRange": "*", "destinationPortRange": "80", "sourceAddressPrefix": "*", "destinationAddressPrefix": "*", "access": "Allow", "priority": 110, "direction": "Inbound"}},
                    {"name": "HTTPS", "properties": {"protocol": "Tcp", "sourcePortRange": "*", "destinationPortRange": "443", "sourceAddressPrefix": "*", "destinationAddressPrefix": "*", "access": "Allow", "priority": 120, "direction": "Inbound"}},
                    {"name": "NFS", "properties": {"protocol": "Tcp", "sourcePortRange": "*", "destinationPortRange": "2049", "sourceAddressPrefix": "*", "destinationAddressPrefix": "*", "access": "Allow", "priority": 130, "direction": "Inbound"}},
                    {"name": "DNS_TCP", "properties": {"protocol": "Tcp", "sourcePortRange": "*", "destinationPortRange": "53", "sourceAddressPrefix": "*", "destinationAddressPrefix": "*", "access": "Allow", "priority": 140, "direction": "Inbound"}},
                    {"name": "DNS_UDP", "properties": {"protocol": "Udp", "sourcePortRange": "*", "destinationPortRange": "53", "sourceAddressPrefix": "*", "destinationAddressPrefix": "*", "access": "Allow", "priority": 150, "direction": "Inbound"}},
                ]
            }
        }
    ])

    # --- Server Resources ---
    if not args.cli_only:
        # RHUA (on RHEL 8)
        arm_template["resources"].extend(create_vm_resources(f"{args.name}-rhua", "RHUA", "RHEL8", args.location, add_data_disk=True))
        # CDS Nodes
        for i in range(1, args.cds + 1):
            cds_os = "RHEL8"
            if args.cds_diversity:
                cds_os = "RHEL9" if i % 2 == 0 else "RHEL8"
            arm_template["resources"].extend(create_vm_resources(f"{args.name}-cds{i}", "CDS", cds_os, args.location))
        # HAProxy Nodes
        for i in range(1, args.haproxy + 1):
            arm_template["resources"].extend(create_vm_resources(f"{args.name}-haproxy{i}", "HAProxy", "RHEL8", args.location))
    # NFS Server
    if args.nfs:
        arm_template["resources"].extend(create_vm_resources(f"{args.name}-nfs", "NFS", "RHEL8", args.location, add_data_disk=True))
    # DNS Server
    if args.dns:
        arm_template["resources"].extend(create_vm_resources(f"{args.name}-dns", "DNS", "RHEL8", args.location))
    # Test Machine
    if args.test:
        arm_template["resources"].extend(create_vm_resources(f"{args.name}-test", "TEST", "RHEL8", args.location))

    # --- Client Resources ---
    os_map = {7: "RHEL7", 8: "RHEL8", 9: "RHEL9"}
    for ver, os_str in os_map.items():
        for i in range(1, args.__getattribute__(f"cli{ver}") + 1):
            arm_template["resources"].extend(create_vm_resources(f"{args.name}-cli{ver}-{i}", "CLI", os_str, args.location))

    # --- Dry Run or Deploy ---
    template_json = json.dumps(arm_template, indent=4)
    if args.dry_run:
        logging.info("Dry run selected. ARM Template would be:")
        print(template_json)
        sys.exit(0)

    # --- Azure Deployment ---
    try:
        credential = DefaultAzureCredential()
        resource_client = ResourceManagementClient(credential, args.subscription_id)
        network_client = NetworkManagementClient(credential, args.subscription_id)

        logging.info(f"Creating/updating resource group '{args.resource_group}' in location '{args.location}'...")
        resource_client.resource_groups.create_or_update(args.resource_group, {"location": args.location})

        logging.info(f"Starting deployment '{deployment_name}'...")
        deployment_properties = {'mode': 'Incremental', 'template': arm_template}
        poller = resource_client.deployments.begin_create_or_update(
            args.resource_group,
            deployment_name,
            {'properties': deployment_properties}
        )
        
        deployment_result = poller.result(timeout=args.timeout * 60)
        logging.info(f"Deployment finished with state: {deployment_result.properties.provisioning_state}")

        if deployment_result.properties.provisioning_state != "Succeeded":
            logging.error("Deployment failed. Please check the Azure portal for details.")
            sys.exit(1)

        # --- Generate Inventory File ---
        logging.info("Deployment successful. Generating Ansible inventory file...")
        inventory_file = f"{args.name}-inventory.cfg"
        
        host_groups = {"RHUA": [], "CDS": [], "HAPROXY": [], "NFS": [], "DNS": [], "TEST": [], "CLI": []}
        
        for resource in deployment_result.properties.output_resources:
            if "Microsoft.Compute/virtualMachines" in resource.id:
                vm_name = resource.id.split('/')[-1]
                pip_name = f"{vm_name}-pip"
                public_ip_obj = network_client.public_ip_addresses.get(args.resource_group, pip_name)
                
                role = "UNKNOWN"
                vm_obj = network_client.virtual_machines.get(args.resource_group, vm_name, expand='instanceView')
                if vm_obj.tags and 'Role' in vm_obj.tags:
                    role = vm_obj.tags['Role']

                if public_ip_obj.dns_settings:
                    hostname = public_ip_obj.dns_settings.fqdn
                    host_entry = hostname
                    if args.ssh_key_path:
                        host_entry += f' ansible_ssh_private_key_file={args.ssh_key_path}'
                    if role in host_groups:
                        host_groups[role].append(host_entry)

        with open(inventory_file, 'w') as f:
            for group, hosts in host_groups.items():
                if hosts:
                    f.write(f"[{group}]\n")
                    f.write("\n".join(hosts))
                    f.write("\n\n")
        
        logging.info(f"Inventory file '{inventory_file}' created.")
        with open(inventory_file, 'r') as f:
            print(f.read())

    except HttpResponseError as e:
        logging.error(f"An Azure API error occurred: {e.message}")
        sys.exit(1)
    except Exception as e:
        logging.error(f"An unexpected error occurred: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
