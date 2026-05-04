# RangerV2
This script is meant to replace the original Ranger Powershell script created by Elwood Innis. The main difference is that this script does not rely on Ludus which has caused us many problems, and created unneeded complexities.

# Installation
The recommended installation method is to create a python virtual environment and install the required packages in the venv.
```
$ python3 -m venv ./venv
$ source ./venv/bin/activate # on Linux
$ ./venv/Scripts/activate # on Windows
$ python3 -m pip install -r requirements.txt
```
NOTE: on Windows `Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser` is likely needed.
NOTE: on Windows replace the `python3` command with `python`

Before any ranges can be deployed, each node must have a router, which will route each ranges individual router. The individual routers also require their own template. All of this can be created automatically when provided with a Debian generic image from https://cloud.debian.org/images/cloud/.
NOTE: The image should be of type "generic" (no other types have been tested) with architecture "amd64" with a ".qcow2" extension. Only Debian 13 (trixie) has been tested.

To do this, download the image onto a node, create a VM without a disk and no network, and import the disk, then convert it to a template and add the disk to the boot order. You will also likely want to set the template to start on boot.
```
# cd /tmp
# wget --content-disposition <url>
# qm disk import <vmid> <image-path> <shared-storage> --target-disk scsi0
```

Everything from the snippets directory must also be copied to each nodes snippets directory on `local` storage (typically `/var/lib/vz/snippets`). Ensure that local storage supports snippets.

Each node must also have the bridge specified in `wlan_bridge` in `conf.yaml`. This interface will be used by the per node routers to access the internet.

Now the `create_routers` command can be run, provided it is configured correctly to authenticate. You must specify the debian template in the config file.

The lack of automation for these steps is caused by the lack of support for uploads of anything other than ISO images in the Proxmox API. It could be scripted through ssh access, however I did not want to require additional credentials, or complicate anything, especially for a step which only happens once.

# Configuration
The main configuration is by default read from `./conf.yaml` or it can be specified from the command line with `--conf` or `-c`. It is a yaml file with the following specifications:
```
url: "<ip>"
user: "<user>@<realm>"
api_token_id: "<token name>"
api_token: "<api token>"
nodes: ["node1", "node2", ...]
wlan_bridge: <bridge with internet access>
debian_router_template: <debian template name>
```

# Range Configuration
Range yaml files have the following specifications:
```
range_name: <name>
vms:
  - template_name: <template name>
    ram: <ram in MB>
    cores: <amount of cpu cores>
  - ...
```

# Creating and Deploying for Users with a CSV
Users can be created with a CSV, with the create_users command. Example CSV:
```
email,firstname,lastname
testuser@example.com,Test,User
jdoe@example.com,John,Doe
```
The user name will be the part of their email before the "@" sign. They will be created in the "pve" realm, so for example, "user@example.com" becomes "user@pve". Creating users will create random passwords for each of them, it is recommended to save this output by piping the command into `tee`, e.g., `python3 main.py create_users --userlist users.csv | tee user_info.txt`

Ranges can also be created and retired for a list of users with the deploy_range_userlist and retire_range_userlist commands respectively. Example CSV:
```
user,node
jdoe@pve,node1
testuser@pve,node2
```

# Technical Notes
Since this does not rely on extra software on the server side, it uses data on proxmox to show which resources belong to a specific range, this is a tag for VMs, and a comment for network bridges. Make sure to not change these, otherwise retiring these ranges with this tool will not work properly.