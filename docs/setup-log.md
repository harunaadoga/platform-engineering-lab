# Setup Log

A step-by-step record of building a small HPC cluster from scratch on
a single Proxmox hypervisor. This is a learning/practice lab, not a
production deployment.

## What is all this stuff?

**HPC (High Performance Computing)** is how universities and research
labs run large computational workloads -- simulations, genomics, machine
learning training, anything that needs more power than a single machine.
An HPC cluster is a group of servers (nodes) that work together, managed
by a job scheduler that decides which jobs run where.

**[Slurm](https://slurm.schedmd.com/documentation.html)** is the most
widely used HPC job scheduler. Researchers submit jobs (scripts that need
CPU, memory, GPUs) and Slurm queues them, allocates resources, and runs
them on the right nodes. It has three main daemons:

- **slurmctld** (controller) -- the brain. Accepts jobs, manages the
  queue, decides where things run
- **slurmdbd** (database daemon) -- tracks accounting: who ran what,
  for how long, using which resources
- **slurmd** (node daemon) -- runs on each compute node, actually
  launches and monitors jobs

**[Munge](https://dun.github.io/munge/)** handles authentication
between Slurm daemons. Every node shares the same secret key, and munge
uses it to verify that requests are coming from trusted machines in the
cluster.

**[OpenTofu](https://opentofu.org/)** is an open-source infrastructure
as code tool (fork of Terraform). We use it to define and provision the
VMs on Proxmox.

**[Ansible](https://docs.ansible.com/)** is a configuration management
tool. Instead of SSHing into each node and running commands manually, you
describe what you want and Ansible does it across all nodes at once.

**[Proxmox VE](https://www.proxmox.com/en/proxmox-virtual-environment/overview)**
is an open-source virtualisation platform. It runs the VMs that make up
our cluster.

## A note on approach

This lab uses Ansible **ad-hoc commands** (`ansible <group> -m <module>`)
rather than playbooks for most of the setup. In production you'd write
proper playbooks and roles that are idempotent and version-controlled.
Ad-hoc commands are used here deliberately to learn what each step
actually does before abstracting it into automation. Hit the ground
running, understand the parts, then formalise later.

## Phase 1: Infrastructure as Code

**Proxmox template**

A Rocky Linux 9 cloud image was imported as a Proxmox template (VMID
9000) with cloud-init support and the QEMU guest agent enabled. All VMs
clone from this template.

**OpenTofu provisioning**

Six VMs are defined in `tofu/foundation/main.tf` using the `bpg/proxmox`
provider (~> 0.66). Each VM gets its specs from a locals map -- cores,
memory, disk size. Cloud-init handles the initial user account (`rocky`),
SSH key injection, and DNS domain (`gida.lab`).

The API token is passed as a sensitive variable (`TF_VAR_pve_api_token`),
never stored in the repo.

```bash
cd tofu/foundation
tofu init
tofu plan     # review before applying
tofu apply
```

State files (`*.tfstate`) are in `.gitignore`.

**Ansible bootstrap inventory**

A static inventory (`ansible/inventory/bootstrap.ini`) groups the nodes
by role. This is used for initial setup before any dynamic inventory is
in place.

## Phase 2: Cluster Services

**DNS (/etc/hosts)**

Cloud-init ships with `manage_etc_hosts: true`, which overwrites
`/etc/hosts` on every boot. This was disabled on all nodes so that
manually-added entries persist:

```bash
ansible rocky_hosts -b -m shell -a \
  "sed -i 's/manage_etc_hosts: true/manage_etc_hosts: false/' /etc/cloud/cloud.cfg"
```

Each node has entries for all other nodes in `/etc/hosts`.

**Time synchronisation (chrony)**

Rocky 9 ships with chrony installed and enabled. All nodes are synced
to public NTP pools. No additional config was needed. Munge requires
clocks to be within 120 seconds of each other.

**Munge (shared authentication)**

Munge provides the authentication layer Slurm uses to verify that
requests come from trusted nodes. Setup:

1. Install munge on all nodes (`dnf install -y munge munge-libs`)
2. Generate a shared key on the controller (`create-munge-key`)
3. Copy the key to every other node (`/etc/munge/munge.key`, owned by
   `munge:munge`, mode 0400)
4. Enable and start the munge service everywhere

Verification: `munge -n | unmunge | grep STATUS` should show `Success`
on every node.

**Inter-node SSH (rocky user)**

Cluster nodes need to SSH to each other without passwords. Slurm uses
this for job steps (`srun`), and you'll need it to check output files
on compute nodes. Without it, `sbatch` output ends up on the compute
node's local disk and you can't retrieve it from login01.

Generate a keypair on the controller and distribute it to all nodes so
any node can reach any other:

```bash
# Generate a key on the controller (as rocky)
ansible slurm_control -m command -a \
  "ssh-keygen -t ed25519 -f /home/rocky/.ssh/id_ed25519 -N '' -C 'rocky@cluster'" \
  -b --become-user=rocky

# Grab the public key
ansible slurm_control -m command -a \
  "cat /home/rocky/.ssh/id_ed25519.pub" -b --become-user=rocky
```

Copy the public key output, then push it to all nodes:

```bash
ansible all -m authorized_key -a \
  "user=rocky key='ssh-ed25519 AAAA... rocky@cluster'" -b
```

Copy the private key to all nodes too (so rocky can SSH from any node
to any other):

```bash
ansible slurm_control -m fetch -a \
  "src=/home/rocky/.ssh/id_ed25519 dest=/tmp/cluster_key flat=yes" \
  -b --become-user=rocky

ansible all -m copy -a \
  "src=/tmp/cluster_key dest=/home/rocky/.ssh/id_ed25519 owner=rocky group=rocky mode=0600" -b
```

Delete the temporary copy from your local machine when done:

```bash
rm /tmp/cluster_key
```

Test from login01:

```bash
ssh rocky@login01 "ssh compute01 hostname"
```

**NFS shared filesystems**

Without shared storage, job scripts and output files only exist on the
node where they were created. A job submitted from login01 runs on a
compute node, but the compute node has its own separate `/home/rocky`
-- it can't see your scripts, and you can't see its output. NFS gives
every node the same view of the same files.

The NFS server runs on `nfs01`. It exports two directories:

- `/export/home` -- shared home directories for cluster users
- `/export/scratch` -- temporary working space for jobs

Do **not** mount NFS over `/home`. The `rocky` user's home directory,
SSH authorized_keys, and Ansible's temp directory all live under
`/home/rocky`. Mounting NFS over `/home` buries the authorized_keys
file, locks out SSH access on every client node, and requires console
recovery on each VM individually. Mount at `/nfs/home` and
`/nfs/scratch` instead.

Install NFS server on nfs01 and create the export directories:

```bash
ansible nfs01.gida.lab -b -m dnf -a "name=nfs-utils state=present"
ansible nfs01.gida.lab -b -m file -a "path=/export/home state=directory"
ansible nfs01.gida.lab -b -m file -a "path=/export/scratch state=directory"
```

Configure the exports. Adjust the subnet (`192.168.0.0/24`) to match
your network:

```bash
ansible nfs01.gida.lab -b -m copy -a "content='/export/home    192.168.0.0/24(rw,sync,no_subtree_check,no_root_squash)
/export/scratch  192.168.0.0/24(rw,sync,no_subtree_check,no_root_squash)
' dest=/etc/exports"
```

Enable and start the NFS server:

```bash
ansible nfs01.gida.lab -b -m systemd -a "name=nfs-server state=started enabled=yes"
ansible nfs01.gida.lab -b -m shell -a "exportfs -rav"
```

Install NFS client on all other nodes and create mount points:

```bash
ansible 'all:!nfs01.gida.lab' -b -m dnf -a "name=nfs-utils state=present"
ansible 'all:!nfs01.gida.lab' -b -m file -a "path=/nfs/home state=directory"
ansible 'all:!nfs01.gida.lab' -b -m file -a "path=/nfs/scratch state=directory"
```

Add fstab entries so mounts persist across reboots (`_netdev` tells
the system to wait for the network before mounting):

```bash
ansible 'all:!nfs01.gida.lab' -b -m mount -a \
  "src=nfs01:/export/home path=/nfs/home fstype=nfs opts=defaults,_netdev state=mounted"
ansible 'all:!nfs01.gida.lab' -b -m mount -a \
  "src=nfs01:/export/scratch path=/nfs/scratch fstype=nfs opts=defaults,_netdev state=mounted"
```

Verify from any node:

```bash
ansible all -m shell -a "df -hT | grep nfs"
```

Every node except nfs01 should show both mounts. Test that files are
actually shared:

```bash
ansible login01.gida.lab -m shell -a "echo 'hello from login01' > /nfs/home/test.txt"
ansible compute01.gida.lab -m shell -a "cat /nfs/home/test.txt"
```

If compute01 sees the file, shared storage is working. Now when you
run jobs from `/nfs/home`, the script and its output are visible
from every node.

**Slurm installation**

System users need consistent UIDs across the cluster. When dnf creates
system users, each node picks the next available UID from its own pool,
so you end up with different UIDs on different nodes. Create them
explicitly with fixed values:

```bash
ansible rocky_hosts -b -m group -a "name=slurm gid=64030 system=yes"
ansible rocky_hosts -b -m user -a "name=slurm uid=64030 group=slurm system=yes shell=/sbin/nologin"
```

Munge was already installed but its UIDs were inconsistent. Fix:

```bash
ansible rocky_hosts -b -m shell -a "systemctl stop munge"
ansible rocky_hosts -b -m shell -a "groupmod -g 64031 munge && usermod -u 64031 -g 64031 munge"
ansible rocky_hosts -b -m shell -a "chown -R munge:munge /etc/munge /var/log/munge /var/lib/munge /run/munge"
ansible rocky_hosts -b -m systemd -a "name=munge state=started"
```

Make sure EPEL is installed on all nodes (login01 and nfs01 were
missing it in our case):

```bash
ansible rocky_hosts -b -m dnf -a "name=epel-release state=present"
```

Install Slurm packages (version 22.05.11-2.el9):

```bash
ansible rocky_hosts -b -m dnf -a "name=slurm state=present"
ansible compute -b -m dnf -a "name=slurm-slurmd state=present"
ansible slurm_control -b -m dnf -a "name=slurm-slurmctld,slurm-slurmdbd,mariadb-server state=present enablerepo=crb"
```

**MariaDB and slurmdbd**

Start MariaDB and create the accounting database:

```bash
ansible slurm_control -b -m systemd -a "name=mariadb state=started enabled=yes"
ansible slurm_control -b -m shell -a "mysql -e \"CREATE DATABASE IF NOT EXISTS slurm_acct_db; CREATE USER IF NOT EXISTS 'slurm'@'localhost' IDENTIFIED BY '<your-password>'; GRANT ALL ON slurm_acct_db.* TO 'slurm'@'localhost'; FLUSH PRIVILEGES;\""
```

Deploy `slurmdbd.conf` to the controller. This file contains the DB
password, so mode 0600 and owned by slurm:slurm. Don't commit it to
git.

```bash
ansible slurm_control -b -m copy -a "content='AuthType=auth/munge
DbdHost=slurm-ctrl01
StorageType=accounting_storage/mysql
StorageHost=localhost
StorageLoc=slurm_acct_db
StorageUser=slurm
StoragePass=<your-password>
LogFile=/var/log/slurm/slurmdbd.log
PidFile=/run/slurmdbd.pid
' dest=/etc/slurm/slurmdbd.conf owner=slurm group=slurm mode=0600"
```

Create the log directory and start slurmdbd:

```bash
ansible slurm_control -b -m file -a "path=/var/log/slurm state=directory owner=slurm group=slurm"
ansible slurm_control -b -m systemd -a "name=slurmdbd state=started enabled=yes"
```

**slurm.conf and cluster bring-up**

Deploy `slurm.conf` identically to all nodes. This must be the same
file everywhere. Adjust `RealMemory` to match your VMs -- check with
`free -m` and subtract 10-15% for the OS. We used 1600 (our VMs
report around 1707MB usable):

```bash
ansible rocky_hosts -b -m copy -a "content='ClusterName=gida
SlurmctldHost=slurm-ctrl01
MpiDefault=none
ProctrackType=proctrack/cgroup
ReturnToService=1
SlurmctldPidFile=/run/slurmctld.pid
SlurmctldPort=6817
SlurmdPidFile=/run/slurmd.pid
SlurmdPort=6818
SlurmdSpoolDir=/var/spool/slurmd
SlurmUser=slurm
StateSaveLocation=/var/spool/slurmctld
SwitchType=switch/none
TaskPlugin=task/affinity
SchedulerType=sched/backfill
SelectType=select/cons_tres
SlurmctldLogFile=/var/log/slurm/slurmctld.log
SlurmdLogFile=/var/log/slurm/slurmd.log
AccountingStorageType=accounting_storage/slurmdbd
AccountingStorageHost=slurm-ctrl01
JobAcctGatherType=jobacct_gather/linux
NodeName=compute01 CPUs=2 RealMemory=1600 State=UNKNOWN
NodeName=compute02 CPUs=2 RealMemory=1600 State=UNKNOWN
PartitionName=batch Nodes=compute01,compute02 Default=YES MaxTime=INFINITE State=UP
' dest=/etc/slurm/slurm.conf owner=slurm group=slurm mode=0644"
```

Create spool and log directories:

```bash
ansible slurm_control -b -m file -a "path=/var/spool/slurmctld state=directory owner=slurm group=slurm"
ansible compute -b -m file -a "path=/var/spool/slurmd state=directory owner=slurm group=slurm"
ansible rocky_hosts -b -m file -a "path=/var/log/slurm state=directory owner=slurm group=slurm"
```

**Firewall**

Rocky 9 runs firewalld by default. Slurm ports must be opened or
slurmctld can't reach the compute daemons (nodes show as `unk*`):

```bash
ansible rocky_hosts -b -m firewalld -a "port=6817/tcp permanent=yes state=enabled immediate=yes"
ansible rocky_hosts -b -m firewalld -a "port=6818/tcp permanent=yes state=enabled immediate=yes"
```

If any nodes don't have firewalld installed (login01 and nfs01 in our
case), the ansible firewalld module will fail on those. No action
needed -- no firewall means no ports to open.

**Start the daemons**

Order matters: slurmctld first, then slurmd on the compute nodes.

```bash
ansible slurm_control -b -m systemd -a "name=slurmctld state=started enabled=yes"
ansible compute -b -m systemd -a "name=slurmd state=started enabled=yes"
```

Check the cluster:

```bash
ansible slurm_control -b -m shell -a "sinfo"
```

If nodes show `idle`, you're good. If they show `drain`, check why:

```bash
ansible slurm_control -b -m shell -a "scontrol show node compute01"
```

Look at the `Reason=` field. If it says "Low RealMemory", reduce
`RealMemory` in slurm.conf, redeploy, restart both daemons, then
undrain:

```bash
ansible slurm_control -b -m shell -a "scontrol update nodename=compute[01-02] state=undrain"
```

**Job testing**

Submit jobs from the login node to verify the full pipeline:

```bash
ansible login_nodes -b -m shell -a "su - rocky -c 'srun hostname'"
ansible login_nodes -b -m shell -a "su - rocky -c 'srun -N2 hostname'"
```

The first should return one compute node hostname, the second should
return both.

## Still To Do

- [x] Slurm installation and configuration
- [x] MariaDB for Slurm accounting (slurm-ctrl01)
- [x] slurmdbd and slurmctld on the controller
- [x] slurmd on compute nodes
- [x] Slurm client tools on login01
- [x] Job submission testing
- [ ] Prometheus and Grafana on mon01
- [ ] GPU passthrough to a compute node
- [ ] node_exporter role (systemd unit needs fixing)

## Lessons Learned

- Cloud-init's `manage_etc_hosts: true` will silently overwrite your
  `/etc/hosts` on reboot. Disable it early.
- Never mount shared storage over `/home` on nodes where SSH key auth
  is configured. Use a separate mount point like `/nfs/home`.
- SELinux context matters: files created while NFS is mounted over a
  directory inherit `nfs_t` context. `sshd` needs `ssh_home_t` on
  `authorized_keys`. If this happens, unmount first, then
  `restorecon -Rv /home/<user>/.ssh`.
- Proxmox serial console (`qm terminal`) garbles multi-line pastes.
  Paste one line at a time.
- zsh treats `!` as history expansion in double-quoted and unquoted
  strings. Single-quote Ansible host patterns containing `!`:
  `'rocky_hosts:!storage'`.
- System user UIDs (munge, slurm) must be consistent across all nodes.
  When dnf creates system users, each node picks the next available UID
  from its own pool. Fix with `usermod -u` and `groupmod -g` to a fixed
  value (we used 64030 for slurm and 64031 for munge).
- `RealMemory` in slurm.conf is not the VM's total RAM. The kernel and
  services use some of it. Set it 10-15% below what `free` reports or
  Slurm will drain the node with "Low RealMemory".
- Rocky 9 has firewalld enabled by default. Slurm needs ports 6817
  (slurmctld) and 6818 (slurmd) opened or nodes show as `unk*`.
- Without shared storage, `sbatch` jobs write output to the compute
  node's local `/home`. The file exists but you can't see it from
  login01. Use `srun` for quick tests (output comes back to your
  terminal) and set up NFS before relying on `sbatch`.
- Cluster nodes need inter-node SSH for Slurm job steps. Generate one
  keypair and distribute both halves to all nodes so rocky can SSH
  from any node to any other.
- Not all nodes may have the same packages. login01 and nfs01 were
  missing EPEL (and firewalld). Check before assuming `ansible all`
  will just work.
