#    RangerV2: automate deployment of sets of VMs
#    Copyright (C) 2026 Robbie Loewen-Ross
#
#    This program is free software: you can redistribute it and/or modify
#    it under the terms of the GNU General Public License as published by
#    the Free Software Foundation, either version 3 of the License, or
#    (at your option) any later version.
#
#    This program is distributed in the hope that it will be useful,
#    but WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#    GNU General Public License for more details.
#
#    You should have received a copy of the GNU General Public License
#    along with this program.  If not, see <https://www.gnu.org/licenses/>.

import sys
import os
import time
import random
import csv
import string
import secrets
import yaml
from schema import Schema
import argparse
from proxmoxer import ProxmoxAPI

version = "1.0.0"

random.seed(time.time_ns())

def get_random_proxmox_mac():
    return "BC:24:11:{:02X}:{:02X}:{:02X}".format(random.randint(0, 255), random.randint(0, 255), random.randint(0, 255))

def wait_for_vm_creation(pve, vmid):
    vm_created = False
    for _ in range(60):
        time.sleep(5)
        if vmid in [ vm['vmid'] for vm in pve.cluster.resources.get(type="vm") ]:
            vm_created = True
            break
    if not vm_created:
        raise TimeoutError("timed out waiting for vm {} to be created".format(vmid))
    return

def node_to_zone(node):
    normalized_name = node.replace("-", "0").replace("_", "0")
    return "rngr{}{}".format(normalized_name[:2], normalized_name[-2:])

def create_sdns(pve, nodes):
    for node in nodes:
        pve.cluster.sdn.zones.post(
            type="simple",
            zone=node_to_zone(node),
            nodes=node,
            ipam="pve",
            dhcp="dnsmasq",
        )

    pve.cluster.sdn.put()

def get_free_vmid(pve):
    vmids = [ vm['vmid'] for vm in pve.cluster.resources.get(type="vm") ]
    vmids.sort
    newid = 100
    for vmid in vmids:
        if newid == vmid:
            newid += 1
    return newid

def name_to_node_and_vmid(pve, name):
    vms = pve.cluster.resources.get(type="vm")
    vmid = None
    node = None
    for vm in vms:
        if 'name' in vm and vm['name'] == name:
            if vmid != None: # intentionally dont return early so we can check for duplicate vm names to prevent unintended behaviour
                raise LookupError("can not have duplicate vm template names")
            vmid = vm['vmid']
            node = vm['node']
    if vmid == None:
        raise LookupError("vm template not found")
    return node, vmid

def get_free_ranger_vnet(pve, node):
    vnets = [ vnet['vnet'] for vnet in filter(lambda x: x['zone'] == node_to_zone(node) if 'zone' in x else False, pve.cluster.sdn.vnets.get()) ]

    i = 0
    while True:
        free_vnet = "rng{:05d}".format(i)
        if free_vnet not in vnets:
            return free_vnet
        i += 1

def get_free_ranger_subnet(pve, node):
    vnets = [ vnet['vnet'] for vnet in filter(lambda x: x['zone'] == node_to_zone(node) if 'zone' in x else False, pve.cluster.sdn.vnets.get()) ]
    subnet_ips = []
    for vnet in vnets:
        subnets = pve.cluster.sdn.vnets(vnet).subnets.get()
        for subnet in subnets:
            subnet_ips.append(subnet['network'])

    for second_octet in range(0, 255):
        for third_octet in range(0, 255):
            new_subnet_ip = f"10.{second_octet}.{third_octet}.0"
            if new_subnet_ip not in subnet_ips:
                return new_subnet_ip

def deploy_range(pve, rangefile, user, node, router_template):
    with open(rangefile, "r") as f:
        config = yaml.safe_load(f)
    
    config_schema = Schema({
        'range_name': str,
        'vms': [{
            'template_name': str,
            'ram': int,
            'cores': int,
        }],
    })
    config = config_schema.validate(config)

    if user not in [ user['userid'] for user in pve.access.users.get() ]:
        raise LookupError("user not found")

    if node not in [ node['node'] for node in pve.nodes.get() ]:
        raise LookupError("node not found")

    tag = user.partition("@")[0] + '-' + config['range_name']

    range_vnet = get_free_ranger_vnet(pve, node)
    range_vnet_alias = "ranger_{}_{}".format(user.partition("@")[0], config['range_name'])
    pve.cluster.sdn.vnets.post(vnet=range_vnet, zone=node_to_zone(node), alias=range_vnet_alias)
    range_subnet_ip = get_free_ranger_subnet(pve, node);
    range_subnet_ip_3_octets = ".".join(range_subnet_ip.split(".")[:3])
    range_gateway_ip = range_subnet_ip_3_octets + ".1"
    range_dhcp_start = range_subnet_ip_3_octets + ".20"
    range_dhcp_end = range_subnet_ip_3_octets + ".254"
    pve.cluster.sdn.vnets(range_vnet).subnets.post(**{
        "subnet": "{}/24".format(range_subnet_ip),
        "type": "subnet",
        "gateway": range_gateway_ip,
        "dhcp-range": f"start-address={range_dhcp_start},end-address={range_dhcp_end}",
        "snat": 1,
    })
    pve.cluster.sdn.put()

    print(f"created \"{range_vnet}\" on node \"{node}\"")

    for vm_config in config['vms']:
        template_node, template_vmid = name_to_node_and_vmid(pve, vm_config['template_name'])
        newid = get_free_vmid(pve)
        vm_name = user.partition("@")[0] + '-' + vm_config['template_name']
        pve.nodes(template_node).qemu(template_vmid).clone.post(newid=newid, target=node, name=vm_name)
        wait_for_vm_creation(pve, newid)
        
        vm = pve.nodes(node).qemu(newid)
        vm.config.post(tags=tag, memory=vm_config['ram'], cores=vm_config['cores'], net0="virtio={},bridge={}".format(get_random_proxmox_mac(), range_vnet))
        
        pve.access.acl.put(path="/vms/{}".format(newid), roles="PVEVMUser", users=user)

        print(f"deployed \"{vm_name}\" with id {newid} for user \"{user}\" on node \"{node}\"")

def retire_range(pve, rangefile, user):
    with open(rangefile, "r") as f:
        config = yaml.safe_load(f)
    
    config_schema = Schema({
        'range_name': str,
        'vms': [{
            'template_name': str,
            'ram': int,
            'cores': int,
        }],
    })
    config = config_schema.validate(config)

    vms = [ (vm['vmid'], vm['node'], vm['tags'] if 'tags' in vm else None) for vm in pve.cluster.resources.get(type="vm") ]
    tag = user.partition("@")[0] + '-' + config['range_name']
    vms = filter(lambda x: tag in x[2].split(',') if x[2] else False, vms)
    node = None
    for vm in vms:
        node = vm[1]
        pve.nodes(vm[1]).qemu(vm[0]).status.stop.post()
        while pve.nodes(vm[1]).qemu(vm[0]).status.current.get()['status'] != 'stopped':
            time.sleep(5)
        pve.nodes(vm[1]).qemu(vm[0]).delete()
        print("deleted vm \"{}\"".format(vm[0]))
    if node == None:
        raise LookupError("can't find range")

    vnets = [ (vnet['vnet'], vnet['alias'] if 'alias' in vnet else None) for vnet in pve.cluster.sdn.vnets.get() ]
    for vnet in vnets:
        if vnet[1] != None and vnet[1] == "ranger_{}_{}".format(user.partition("@")[0], config['range_name']):
            for ip in [ ip['ip'] for ip in filter(lambda x: x['vnet'] == vnet[0], pve.cluster.sdn.ipams.pve.status.get()) ]:
                pve.cluster.sdn.vnets(vnet[0]).ips.delete(zone=node_to_zone(node), ip=ip)
            for subnet in [ subnet['subnet'] for subnet in pve.cluster.sdn.vnets(vnet[0]).subnets.get() ]:
                pve.cluster.sdn.vnets(vnet[0]).subnets(subnet).delete()
            pve.cluster.sdn.vnets(vnet[0]).delete()
    pve.cluster.sdn.put()

def create_users(pve, userlist):
    users_csv = []
    with open(userlist, "r") as f:
        reader = csv.DictReader(f)

        for row in reader:
            users_csv.append(row) # go over entire csv first to catch any syntax errors

    for row in users_csv:
        userid = row['email'].partition('@')[0] + '@pve'
        alphabet = string.ascii_letters + string.digits
        password = ''.join(secrets.choice(alphabet) for i in range(14))
        pve.access.users.post(userid=userid, email=row['email'], firstname=row['firstname'], lastname=row['lastname'], password=password)
        print("created \"{}\" for \"{}\" with password \"{}\"".format(userid, row['email'], password))

def deploy_range_userlist(pve, rangefile, router_template, userlist):
    users_csv = []
    with open(userlist, "r") as f:
        reader = csv.DictReader(f)

        for row in reader:
            users_csv.append(row)
    
    for row in users_csv:
        deploy_range(pve, rangefile, row['user'], row['node'], router_template)

def retire_range_userlist(pve, rangefile, userlist):
    users_csv = []
    with open(userlist, "r") as f:
        reader = csv.DictReader(f)

        for row in reader:
            users_csv.append(row)
    
    for row in users_csv:
        retire_range(pve, rangefile, row['user'])

if __name__ == "__main__":
    os.chdir(os.path.dirname(__file__))

    parser = argparse.ArgumentParser(
        description='deploy ranges on proxmox',
    )
    parser.add_argument('--conf', '-c')
    parser.add_argument('--insecuretls', action='store_true')

    subcommands = parser.add_subparsers(dest='command', required=True)

    version_command = subcommands.add_parser('version')
    
    proxmox_version_commmand = subcommands.add_parser('proxmox_version')

    deploy_range_command = subcommands.add_parser('deploy_range')
    deploy_range_command.add_argument('--rangefile', '-r', required=True)
    deploy_range_command.add_argument('--user', '-u', required=True)
    deploy_range_command.add_argument('--node', '-n', required=True)

    retire_range_command = subcommands.add_parser('retire_range')
    retire_range_command.add_argument('--rangefile', '-r', required=True)
    retire_range_command.add_argument('--user', '-u', required=True)

    create_sdns_command = subcommands.add_parser('create_sdns')
    
    create_users_command = subcommands.add_parser('create_users')
    create_users_command.add_argument('--userlist', '-l', required=True)
    
    deploy_range_userlist_command = subcommands.add_parser('deploy_range_userlist')
    deploy_range_userlist_command.add_argument('--rangefile', '-r', required=True)
    deploy_range_userlist_command.add_argument('--userlist', '-l', required=True)

    retire_range_userlist_command = subcommands.add_parser('retire_range_userlist')
    retire_range_userlist_command.add_argument('--rangefile', '-r', required=True)
    retire_range_userlist_command.add_argument('--userlist', '-l', required=True)

    args = parser.parse_args()

    verify_ssl = not args.insecuretls

    config_file = args.conf or './conf.yaml'
    with open(config_file, "r") as f:
        config = yaml.safe_load(f)

    config_schema = Schema({
        'url': str,
        'user': str,
        'api_token_id': str,
        'api_token': str,
        'nodes': [str],
        'wlan_bridge': str,
        'debian_router_template': str,
    })
    config = config_schema.validate(config)

    pve = ProxmoxAPI(config['url'], user=config['user'], token_name=config['api_token_id'], token_value=config['api_token'], verify_ssl=verify_ssl)

    match args.command:
        case 'version':
            print("RangerV2 version: " + version)
        case 'proxmox_version':
            print(pve.version.get())
        case 'create_sdns':
            create_sdns(pve, config['nodes'])
        case 'deploy_range':
            deploy_range(pve, args.rangefile, args.user, args.node, config['debian_router_template'])
        case 'retire_range':
            retire_range(pve, args.rangefile, args.user)
        case 'create_users':
            create_users(pve, args.userlist)
        case 'deploy_range_userlist':
            deploy_range_userlist(pve, args.rangefile, config['debian_router_template'], args.userlist)
        case 'retire_range_userlist':
            retire_range_userlist(pve, args.rangefile, args.userlist)
        case _:
            print("unknown command") # this should never be reached unless a subcommand has been added that doesnt have a case statement
            sys.exit(1)