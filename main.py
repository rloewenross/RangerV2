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

def create_routers(pve, nodes, template, user, wlan_bridge):
    for node in nodes:
        pve.nodes(node).network.post(iface="ranger", type="bridge", autostart=1)
        pve.nodes(node).network.put()

        template_node, template_vmid = name_to_node_and_vmid(pve, template)
        newid = get_free_vmid(pve)
        vm_name = 'ranger-router-' + node
        pve.nodes(template_node).qemu(template_vmid).clone.post(newid=newid, target=node, name=vm_name)

        wait_for_vm_creation(pve, newid)
        router = pve.nodes(node).qemu(newid)

        net0 = "virtio={},bridge={}".format(get_random_proxmox_mac(), wlan_bridge)
        net1 = "virtio={},bridge=ranger".format(get_random_proxmox_mac())
        router.config.post(
                ide1="local:cloudinit",
                cicustom="network=local:snippets/per-node-router-network-config.yaml,user=local:snippets/per-node-router-user-data.yaml",
                net0=net0,
                net1=net1,
                onboot=1,
            )
        router.cloudinit.put()
        
        router.status.start.post()
        
        print(f"deployed router on {node}")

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

def get_free_ranger_bridge_id(pve, node):
    bridges = [ bridge['iface'] for bridge in pve.nodes(node).network.get(type="bridge") ]
    bridges = [ b for b in filter(lambda x: x.startswith('range'), bridges) ] # filters can't be looped over multiple times so it has to be turned into an array
    
    i = 0
    while True:
        free_id = "range{:05d}".format(i)
        if free_id not in bridges:
            return free_id
        i += 1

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

    range_bridge_id = get_free_ranger_bridge_id(pve, node)
    comment = "RANGE {}".format(user.partition("@")[0] + '-' + config['range_name'])
    pve.nodes(node).network.post(iface=range_bridge_id, type="bridge", autostart=1, comments=comment)
    pve.nodes(node).network.put()
    
    print(f"created \"{range_bridge_id}\" on node \"{node}\"")

    router_template_node, router_template_vmid = name_to_node_and_vmid(pve, router_template)
    router_newid = get_free_vmid(pve)
    router_vm_name = user.partition("@")[0] + '-' + config['range_name'] + '-router'
    pve.nodes(router_template_node).qemu(router_template_vmid).clone.post(newid=router_newid, target=node, name=router_vm_name)
    wait_for_vm_creation(pve, router_newid)
    router = pve.nodes(node).qemu(router_newid)
    net0 = "virtio={},bridge=ranger".format(get_random_proxmox_mac())
    net1 = "virtio={},bridge={}".format(get_random_proxmox_mac(), range_bridge_id)
    router.config.post(
            ide1="local:cloudinit",
            cicustom="network=local:snippets/per-range-router-network-config.yaml,user=local:snippets/per-range-router-user-data.yaml",
            net0=net0,
            net1=net1,
            onboot=1,
            tags=tag,
        )
    router.cloudinit.put()
    router.status.start.post()

    print(f"deployed \"{router_vm_name}\" with id {router_newid} on node \"{node}\"")

    for vm_config in config['vms']:
        template_node, template_vmid = name_to_node_and_vmid(pve, vm_config['template_name'])
        newid = get_free_vmid(pve)
        vm_name = user.partition("@")[0] + '-' + vm_config['template_name']
        pve.nodes(template_node).qemu(template_vmid).clone.post(newid=newid, target=node, name=vm_name)
        wait_for_vm_creation(pve, newid)
        
        vm = pve.nodes(node).qemu(newid)
        vm.config.post(tags=tag, memory=vm_config['ram'], cores=vm_config['cores'], net0="virtio={},bridge={}".format(get_random_proxmox_mac(), range_bridge_id))
        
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

    bridges = [ (net['iface'], net['comments'] if 'comments' in net else None) for net in pve.nodes(node).network.get(type="bridge") ]
    comment = "RANGE " + user.partition("@")[0] + '-' + config['range_name'] + '\n'
    for bridge in bridges:
        if comment == bridge[1]:
            pve.nodes(node).network(bridge[0]).delete()
            print("deleted bridge \"{}\"".format(bridge[0]))
    pve.nodes(node).network.put()
    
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

    create_routers_command = subcommands.add_parser('create_routers')
    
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
        case 'deploy_range':
            deploy_range(pve, args.rangefile, args.user, args.node, config['debian_router_template'])
        case 'retire_range':
            retire_range(pve, args.rangefile, args.user)
        case 'create_routers':
            create_routers(pve, config['nodes'], config['debian_router_template'], config['user'], config['wlan_bridge'])
        case 'create_users':
            create_users(pve, args.userlist)
        case 'deploy_range_userlist':
            deploy_range_userlist(pve, args.rangefile, config['debian_router_template'], args.userlist)
        case 'retire_range_userlist':
            retire_range_userlist(pve, args.rangefile, args.userlist)
        case _:
            print("unknown command") # this should never be reached unless a subcommand has been added that doesnt have a case statement
            sys.exit(1)