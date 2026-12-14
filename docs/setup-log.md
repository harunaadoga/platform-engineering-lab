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

Each node has entries for all other nodes in `/etc/hosts`. See the
full network inventory in [architecture.md](architecture.md) for every
host, FQDN, and IP on the lab network.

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

In production HPC, `/home` is an NFS mount so every user sees the same
home directory on every node. We do the same here: `nfs01:/export/home`
is mounted over `/home` on all client nodes.

This requires careful ordering. If you mount NFS over `/home` before
copying SSH keys into the NFS export, you bury the authorized_keys
file and lock out SSH access on every client node. You also need the
SELinux boolean `use_nfs_home_dirs` set to `on` on every client, or
sshd will refuse to read authorized_keys from an NFS mount.

**NFS server setup (nfs01)**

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

**Prepare the NFS home directory**

Before mounting NFS over `/home`, copy SSH keys into the export so
they survive the mount. Create the user directory and `.ssh` on the
NFS server:

```bash
ansible nfs01.gida.lab -b -m file -a \
  "path=/export/home/rocky state=directory owner=rocky group=rocky mode=0700"
ansible nfs01.gida.lab -b -m file -a \
  "path=/export/home/rocky/.ssh state=directory owner=rocky group=rocky mode=0700"
```

Fetch SSH keys from a working node and copy them to the NFS export:

```bash
# authorized_keys (all public keys that can SSH in)
ansible slurm-ctrl01.gida.lab -b -m fetch -a \
  "src=/home/rocky/.ssh/authorized_keys dest=/tmp/rocky-ssh/ flat=yes"
ansible nfs01.gida.lab -b -m copy -a \
  "src=/tmp/rocky-ssh/authorized_keys dest=/export/home/rocky/.ssh/authorized_keys owner=rocky group=rocky mode=0600"

# cluster keypair (for inter-node SSH)
ansible slurm-ctrl01.gida.lab -b -m fetch -a \
  "src=/home/rocky/.ssh/id_ed25519 dest=/tmp/rocky-ssh/id_ed25519 flat=yes"
ansible nfs01.gida.lab -b -m copy -a \
  "src=/tmp/rocky-ssh/id_ed25519 dest=/export/home/rocky/.ssh/id_ed25519 owner=rocky group=rocky mode=0600"

ansible slurm-ctrl01.gida.lab -b -m fetch -a \
  "src=/home/rocky/.ssh/id_ed25519.pub dest=/tmp/rocky-ssh/id_ed25519.pub flat=yes"
ansible nfs01.gida.lab -b -m copy -a \
  "src=/tmp/rocky-ssh/id_ed25519.pub dest=/export/home/rocky/.ssh/id_ed25519.pub owner=rocky group=rocky mode=0644"
```

**SELinux: allow sshd to read NFS home directories**

Rocky Linux has SELinux enabled by default. Without this boolean, sshd
cannot read `authorized_keys` from an NFS mount and all SSH access is
denied. Set this on every client node **before** mounting:

```bash
ansible 'all:!nfs01.gida.lab' -b -m shell -a "setsebool -P use_nfs_home_dirs on"
```

If you forget this step and get locked out, the only way back in is
the Proxmox console (web UI > VM > Console > log in as rocky >
`sudo setsebool -P use_nfs_home_dirs on`). `qm guest exec` is blocked
by default in the QEMU guest agent config, so the hypervisor shell
won't help.

**NFS client setup (all nodes except nfs01)**

Install NFS client on all other nodes:

```bash
ansible 'all:!nfs01.gida.lab' -b -m dnf -a "name=nfs-utils state=present"
```

Update fstab and mount `/home` and `/nfs/scratch`. Do `/home` one
node at a time and verify SSH still works before proceeding:

```bash
# Mount /home from NFS (test on one node first)
ansible compute01.gida.lab -b -m shell -a \
  "echo 'nfs01:/export/home  /home  nfs  defaults,_netdev  0 0' >> /etc/fstab"
ansible compute01.gida.lab -b -m shell -a "mount /home"

# Verify SSH still works
ansible compute01.gida.lab -m ping

# If good, do the rest
ansible 'all:!nfs01.gida.lab:!compute01.gida.lab' -b -m shell -a \
  "echo 'nfs01:/export/home  /home  nfs  defaults,_netdev  0 0' >> /etc/fstab"
ansible 'all:!nfs01.gida.lab:!compute01.gida.lab' -b -m shell -a "mount /home"

# Scratch goes to /nfs/scratch
ansible 'all:!nfs01.gida.lab' -b -m mount -a \
  "src=nfs01:/export/scratch path=/nfs/scratch fstype=nfs opts=defaults,_netdev state=mounted"
```

Verify from any node:

```bash
ansible all -m shell -a "df -hT | grep nfs"
```

Test that files are actually shared across nodes:

```bash
ansible login01.gida.lab -b -m shell -a \
  "su - rocky -c 'echo hello-from-login01 > ~/shared-test.txt'"
ansible compute01.gida.lab -b -m shell -a \
  "su - rocky -c 'cat ~/shared-test.txt'"
```

If compute01 sees the file, shared home directories are working. Slurm
job output now appears in the same home directory regardless of which
compute node ran the job.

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
- [x] Nagios Core on mon01 (10 hosts, FQDNs, ping + SSH checks)
- [x] Lab-wide /etc/hosts (all 10 hosts can resolve each other by FQDN)
- [x] Nagios NRPE (remote CPU, disk, memory, swap checks)
- [ ] Prometheus and Grafana on mon01
- [ ] GPU passthrough to a compute node
- [ ] node_exporter role (systemd unit needs fixing)

## Phase 3: Monitoring with Nagios

### What is Nagios?

[Nagios Core](https://www.nagios.org/) is an open-source infrastructure
monitoring system used widely in HPC and research computing (QMUL, many
UK universities, CERN). It watches your hosts and services, alerts you
when something goes down, and gives you a web dashboard showing cluster
health at a glance.

**Why do we need it?** An HPC cluster has many moving parts -- nodes can
go offline, disks can fill up, NFS mounts can drop, services can crash.
Without monitoring, you only find out when a user complains that their
job failed. Nagios catches problems before users do.

**Key components:**

- **Nagios Core** -- the scheduler that runs checks on a timed cycle and
  tracks state (OK, WARNING, CRITICAL, UNKNOWN)
- **Plugins** -- small executables that do the actual checking
  (check_ping, check_ssh, check_disk, etc.). Nagios itself doesn't know
  how to check anything; plugins do the work and return a status code
- **NRPE** (Nagios Remote Plugin Executor) -- an agent you install on
  remote hosts so Nagios can run plugins locally on those machines
  (needed for checks like disk space or CPU load that can't be done
  remotely). We'll set this up in a later phase
- **Web UI** -- Apache-served CGI interface where you see host/service
  status, history, and reports. Runs on the Nagios server (mon01)

**What can it monitor?**

- Host reachability (ping)
- Services (SSH, HTTP, NFS, Slurm daemons)
- System resources via NRPE (CPU load, disk usage, memory, swap)
- Custom checks (you can write any script that returns 0/1/2/3)

Official docs: [nagios.org/documentation](https://www.nagios.org/documentation)
| Plugin docs: [nagios-plugins.org](https://www.nagios-plugins.org/)

> **Note:** The commands below use example IPs from our lab. Replace
> the `address` fields in Nagios configs and the IPs in `/etc/hosts`
> entries with your own.

### Install Nagios Core on mon01

mon01 is our dedicated monitoring node. It has 2 vCPUs, 2.7 GB RAM, and
~27 GB free disk -- more than enough for Nagios Core.

**Install packages:**

```bash
# Nagios Core + Apache + PHP (for the web UI)
ansible mon01.gida.lab -b -m dnf -a "name=nagios,httpd,php state=present"

# Nagios plugins (install individually -- nagios-plugins-all pulls in
# perl dependencies that fail on minimal Rocky 9)
ansible mon01.gida.lab -b -m dnf -a "name=nagios-plugins-ping,nagios-plugins-ssh,nagios-plugins-load,nagios-plugins-disk,nagios-plugins-procs,nagios-plugins-users,nagios-plugins-swap,nagios-plugins-http state=present"
```

> **Why not `nagios-plugins-all`?** It depends on `nagios-plugins-disk_smb`,
> which needs `perl(utf8::all)`, which needs perl modules not available
> in the Rocky 9 base or EPEL repos. Install only the plugins you need.

**Deal with nginx (if present):**

The Rocky cloud-init template may have nginx pre-installed and running on
port 80. Apache (httpd) needs port 80, so they conflict.

```bash
# Check what's on port 80
ansible mon01.gida.lab -b -m shell -a "ss -tlnp | grep :80"

# If nginx is there, stop and disable it
ansible mon01.gida.lab -b -m systemd -a "name=nginx state=stopped enabled=no"
```

**Set the web UI password and start services:**

```bash
# Create the nagiosadmin user for the web UI
ansible mon01.gida.lab -b -m shell -a "htpasswd -bc /etc/nagios/passwd nagiosadmin nagiosadmin"

# Start and enable httpd and nagios
ansible mon01.gida.lab -b -m systemd -a "name=httpd state=started enabled=yes"
ansible mon01.gida.lab -b -m systemd -a "name=nagios state=started enabled=yes"

# Open port 80 in the firewall
ansible mon01.gida.lab -b -m shell -a "firewall-cmd --add-service=http --permanent; firewall-cmd --reload"
```

> **If httpd fails to start:** check `journalctl -xeu httpd.service` on
> mon01. The most common cause is another web server (nginx) still
> holding port 80. If httpd entered a failed state, reset it first:
> `systemctl reset-failed httpd && systemctl start httpd`

### Accessing the Nagios web UI

Open a browser on any machine that can reach mon01 and go to:

```
http://<mon01-ip>/nagios
```

Or if your `/etc/hosts` has the FQDN:

```
http://mon01.gida.lab/nagios
```

It will prompt for HTTP basic auth. The default credentials we set
above are `nagiosadmin` / `nagiosadmin`. Change this on a real
deployment.

From the left sidebar:

- **Hosts** -- shows all monitored hosts and their UP/DOWN status
- **Services** -- shows every service check (SSH, ping, HTTP, etc.)
  across all hosts
- **Map** -- network topology view with all hosts radiating from the
  Nagios process
- **Host Groups / Service Groups** -- grouped views (useful when you
  have dozens of hosts)
- **Tactical Overview** -- dashboard summary of everything at a glance

### Add cluster hosts to Nagios

Nagios reads host and service definitions from config files. On Rocky 9
the default config lives in `/etc/nagios/objects/` (there is no `conf.d`
directory). Check where yours are loaded from:

```bash
grep ^cfg_ /etc/nagios/nagios.cfg
```

**Create the cluster config file:**

```bash
ansible mon01.gida.lab -b -m copy -a "dest=/etc/nagios/objects/cluster.cfg content='
# Slurm controller
define host {
    use                     linux-server
    host_name               slurm-ctrl01.gida.lab
    alias                   Slurm Controller
    address                 <slurm-ctrl01-ip>
}

# Compute nodes
define host {
    use                     linux-server
    host_name               compute01.gida.lab
    alias                   Compute Node 1
    address                 <compute01-ip>
}

define host {
    use                     linux-server
    host_name               compute02.gida.lab
    alias                   Compute Node 2
    address                 <compute02-ip>
}

# NFS server
define host {
    use                     linux-server
    host_name               nfs01.gida.lab
    alias                   NFS Server
    address                 <nfs01-ip>
}

# Login node
define host {
    use                     linux-server
    host_name               login01.gida.lab
    alias                   Login Node
    address                 <login01-ip>
}

# SSH service on all cluster nodes
define service {
    use                     generic-service
    host_name               slurm-ctrl01.gida.lab,compute01.gida.lab,compute02.gida.lab,nfs01.gida.lab,login01.gida.lab
    service_description     SSH
    check_command           check_ssh
}
'"
```

**What this does:**

- `use linux-server` -- inherits from a template defined in
  `templates.cfg` (includes a default ping check, 5-minute check
  interval, 24x7 monitoring)
- `host_name` -- how it appears in the Nagios UI. Use FQDNs
  (`compute01.gida.lab`) not short names. In production clusters you'll
  have dozens of nodes and FQDNs keep the dashboard unambiguous. It also
  matters later when NRPE agents report back -- the host_name must match
- `address` -- the IP Nagios pings
- The `define service` block adds an SSH check on all 5 nodes. Nagios
  connects to port 22 and verifies sshd responds

**Register the config and reload:**

```bash
# Tell nagios.cfg about the new file
ansible mon01.gida.lab -b -m lineinfile -a \
  "path=/etc/nagios/nagios.cfg \
   insertafter='cfg_file=/etc/nagios/objects/localhost.cfg' \
   line='cfg_file=/etc/nagios/objects/cluster.cfg'"

# Validate config (catches syntax errors before they break nagios)
ansible mon01.gida.lab -b -m shell -a "nagios -v /etc/nagios/nagios.cfg 2>&1 | tail -5"
# Should say: "Things look okay - No serious problems were detected"

# Reload (not restart -- reload picks up config changes without
# losing check history)
ansible mon01.gida.lab -b -m shell -a "systemctl reload nagios"
```

Refresh the Nagios web UI. All 6 hosts (5 cluster nodes + localhost)
should appear under Hosts. Ping checks start immediately; SSH checks
follow on the next service check cycle (up to 5 minutes).

### Rename localhost to mon01.gida.lab

The default `localhost.cfg` that ships with Nagios names the monitoring
server "localhost". That's technically correct (it IS localhost from
Nagios's perspective) but confusing in a cluster dashboard where every
other host has a proper name. In production, you'd see FQDNs everywhere.

To rename it, every reference to `localhost` in `localhost.cfg` needs to
change -- the host definition, every service block, and the hostgroup
`members` line:

```bash
# Replace all occurrences of host_name localhost with the FQDN
ansible mon01.gida.lab -b -m shell -a \
  "sed -i 's/host_name\s\+localhost/host_name                       mon01.gida.lab/g' \
   /etc/nagios/objects/localhost.cfg"

# Also update the alias to something descriptive
ansible mon01.gida.lab -b -m shell -a \
  "sed -i 's/alias\s\+localhost/alias                           Nagios Monitoring Server/' \
   /etc/nagios/objects/localhost.cfg"

# There's also a hostgroup block with members=localhost -- easy to miss.
# If you skip this, nagios -v will fail with:
#   "Error: Could not find any host matching 'localhost'"
ansible mon01.gida.lab -b -m shell -a \
  "sed -i 's/members\s\+localhost/members                         mon01.gida.lab/' \
   /etc/nagios/objects/localhost.cfg"

# Validate and reload
ansible mon01.gida.lab -b -m shell -a "nagios -v /etc/nagios/nagios.cfg 2>&1 | tail -3"
# Should say: "Total Errors: 0" and "Things look okay"
ansible mon01.gida.lab -b -m shell -a "systemctl reload nagios"
```

After reloading, the Nagios UI will show `mon01.gida.lab` instead of
`localhost`.

### Adding a new host to Nagios

When you add a new node to the cluster (say `gpu01.gida.lab`),
here's what to do:

1. **Add a host block** to `/etc/nagios/objects/cluster.cfg`:

```
define host {
    use                     linux-server
    host_name               gpu01.gida.lab
    alias                   GPU Compute Node
    address                 <gpu01-ip>
}
```

2. **Add it to any service checks** you want. Either append to an
   existing comma-separated `host_name` list, or define a new service
   block:

```
define service {
    use                     generic-service
    host_name               gpu01.gida.lab
    service_description     SSH
    check_command           check_ssh
}
```

3. **Validate and reload** (always validate first):

```bash
nagios -v /etc/nagios/nagios.cfg
systemctl reload nagios
```

That's it. The new host appears in the UI on the next page refresh.

### Monitor lab infrastructure (not just the cluster)

A production monitoring server watches everything on the network, not
just the cluster. We have 4 more hosts beyond the Slurm cluster:

- **pve01.gida.lab** -- the Proxmox hypervisor itself
- **m1.gida.lab** -- Mac workstation / Ansible control node
- **gida-16g.gida.lab** -- homelab Ubuntu server
- **ts-router.gida.lab** -- Tailscale router VM

We keep these in a separate config file (`infra.cfg`) from the cluster
nodes. This keeps things organised as the config grows -- cluster nodes
in `cluster.cfg`, infrastructure in `infra.cfg`.

**Create the infra config:**

```bash
ansible mon01.gida.lab -b -m copy -a "dest=/etc/nagios/objects/infra.cfg content='
# Proxmox hypervisor
define host {
    use                     linux-server
    host_name               pve01.gida.lab
    alias                   Proxmox Hypervisor
    address                 <pve01-ip>
}

# Mac workstation
define host {
    use                     linux-server
    host_name               m1.gida.lab
    alias                   Mac M1 Workstation
    address                 <m1-ip>
}

# Homelab server
define host {
    use                     linux-server
    host_name               gida-16g.gida.lab
    alias                   Homelab Server (Ubuntu)
    address                 <gida-16g-ip>
}

# Tailscale router VM
define host {
    use                     linux-server
    host_name               ts-router.gida.lab
    alias                   Tailscale Router
    address                 <ts-router-ip>
}

# SSH checks on infra hosts that run sshd
# (Mac is excluded -- macOS Remote Login is off by default)
define service {
    use                     generic-service
    host_name               pve01.gida.lab,gida-16g.gida.lab,ts-router.gida.lab
    service_description     SSH
    check_command           check_ssh
}
'"
```

**Register and reload:**

```bash
ansible mon01.gida.lab -b -m lineinfile -a \
  "path=/etc/nagios/nagios.cfg \
   insertafter='cfg_file=/etc/nagios/objects/cluster.cfg' \
   line='cfg_file=/etc/nagios/objects/infra.cfg'"

ansible mon01.gida.lab -b -m shell -a "nagios -v /etc/nagios/nagios.cfg 2>&1 | tail -3"
ansible mon01.gida.lab -b -m shell -a "systemctl reload nagios"
```

After reloading, the Nagios UI shows 10 hosts -- all with FQDNs, all
monitored for reachability (ping), and SSH checks on everything that
runs sshd.

### Update /etc/hosts on all nodes

Every host on the network should be able to resolve every other host by
FQDN. The cluster VMs already know about each other from Phase 2. To
add the infrastructure hosts (Proxmox, Mac, homelab server, Tailscale
router) to all 6 cluster VMs at once:

```bash
ansible all -b -m blockinfile -a "path=/etc/hosts block='<pve01-ip> pve01.gida.lab pve01
<m1-ip>  m1.gida.lab m1
<gida-16g-ip> gida-16g.gida.lab gida-16g
<ts-router-ip> ts-router.gida.lab ts-router' marker='# {mark} MANAGED BY ANSIBLE - lab infra'"
```

The Proxmox host and Mac need manual updates (they aren't in the Ansible
inventory). See [architecture.md](architecture.md) for the full
`/etc/hosts` content each host should have.

### What we have so far

- Nagios Core 4.4.14 running on mon01
- Web UI at `http://<mon01-ip>/nagios`
- 10 hosts monitored: 6 cluster nodes + 4 infrastructure hosts
- Ping checks on all 10 hosts, SSH checks on 8 (all except the Mac)
- All hosts use FQDNs in the Nagios UI for production-like readability
- Config split: `cluster.cfg` for Slurm nodes, `infra.cfg` for
  everything else, `localhost.cfg` for mon01 itself

### Phase 3b: NRPE (Remote Plugin Execution)

The basic Nagios setup only tells you "is the host alive?" and "is sshd
running?". To monitor what's happening *inside* each node -- CPU load,
disk usage, swap -- you need an agent on those nodes. That's what
**NRPE** (Nagios Remote Plugin Executor) does.

NRPE has two pieces:

1. **NRPE daemon + plugins** on every monitored node -- listens on port
   5666 and runs checks locally when asked
2. **check_nrpe plugin** on the Nagios server (mon01) -- connects to the
   remote NRPE daemon and asks it to run a named check

When Nagios runs `check_nrpe -H compute01.gida.lab -c check_load`, it
connects to NRPE on compute01, which runs the `check_load` plugin
locally and returns the result. The node decides what commands are
allowed (defined in `/etc/nagios/nrpe.cfg`), so the Nagios server can't
run arbitrary commands.

**Install NRPE and plugins on all nodes:**

```bash
ansible all -b -m dnf -a \
  "name=nrpe,nagios-plugins-load,nagios-plugins-disk,nagios-plugins-procs,nagios-plugins-users,nagios-plugins-swap state=present"
```

**Install the check_nrpe plugin on mon01:**

```bash
ansible mon01.gida.lab -b -m dnf -a "name=nagios-plugins-nrpe state=present"
```

**Configure allowed hosts:**

NRPE only accepts connections from IPs listed in `allowed_hosts` in
`/etc/nagios/nrpe.cfg`. Add your Nagios server's IP:

```bash
ansible all -b -m lineinfile -a \
  "path=/etc/nagios/nrpe.cfg \
   regexp='^allowed_hosts=' \
   line='allowed_hosts=127.0.0.1,::1,<mon01-ip>'"
```

**Open firewall port 5666:**

```bash
ansible all -b -m firewalld -a "port=5666/tcp permanent=yes state=enabled immediate=yes"
```

> **WARNING: firewalld on nodes that never had it.** If a node didn't
> have firewalld installed (login01 and nfs01 in our case), installing
> and starting it brings up default rules that may NOT include SSH.
> You will lock yourself out. Always add the SSH service immediately
> after enabling firewalld on a fresh node:
> `firewall-cmd --add-service=ssh --permanent; firewall-cmd --reload`

**Start and enable NRPE on all nodes:**

```bash
ansible all -b -m systemd -a "name=nrpe state=started enabled=yes"
```

**Verify NRPE connectivity from mon01:**

```bash
/usr/lib64/nagios/plugins/check_nrpe -H slurm-ctrl01.gida.lab
# Should return: NRPE v4.1.2
```

**Add missing NRPE command definitions:**

The default Rocky Linux NRPE config only defines `check_users`,
`check_load`, `check_hda1`, `check_zombie_procs`, and
`check_total_procs`. It does NOT define `check_disk` or `check_swap`.
If you reference an undefined command from Nagios, you get UNKNOWN
status with "Command 'check_disk' not defined".

Add the missing commands to all nodes:

```bash
ansible all -b -m lineinfile -a \
  "path=/etc/nagios/nrpe.cfg \
   line='command[check_disk]=/usr/lib64/nagios/plugins/check_disk -w 20% -c 10% -p /' \
   insertafter='^command\[check_hda1\]'"

ansible all -b -m lineinfile -a \
  "path=/etc/nagios/nrpe.cfg \
   line='command[check_swap]=/usr/lib64/nagios/plugins/check_swap -w 20% -c 10%' \
   insertafter='^command\[check_disk\]'"

ansible all -b -m service -a "name=nrpe state=restarted"
```

**Configure Nagios to use NRPE:**

Add the `check_nrpe` command definition to `/etc/nagios/objects/commands.cfg`
on mon01:

```
define command {
    command_name check_nrpe
    command_line /usr/lib64/nagios/plugins/check_nrpe -H $HOSTADDRESS$ -c $ARG1$
}
```

Add a hostgroup and NRPE service checks to
`/etc/nagios/objects/cluster.cfg` on mon01:

```
define hostgroup {
    hostgroup_name  slurm-cluster
    alias           Slurm Cluster Nodes
    members         slurm-ctrl01.gida.lab,compute01.gida.lab,compute02.gida.lab,nfs01.gida.lab,login01.gida.lab,mon01.gida.lab
}

define service {
    use                     generic-service
    hostgroup_name          slurm-cluster
    service_description     CPU Load
    check_command           check_nrpe!check_load
}

define service {
    use                     generic-service
    hostgroup_name          slurm-cluster
    service_description     Disk Usage
    check_command           check_nrpe!check_disk
}

define service {
    use                     generic-service
    hostgroup_name          slurm-cluster
    service_description     Swap Usage
    check_command           check_nrpe!check_swap
}

define service {
    use                     generic-service
    hostgroup_name          slurm-cluster
    service_description     Current Users
    check_command           check_nrpe!check_users
}

define service {
    use                     generic-service
    hostgroup_name          slurm-cluster
    service_description     Total Processes
    check_command           check_nrpe!check_total_procs
}
```

Using `hostgroup_name` instead of listing hosts individually means new
nodes added to the hostgroup automatically get all 5 checks.

**Validate and reload:**

```bash
nagios -v /etc/nagios/nagios.cfg   # Must show 0 errors
systemctl reload nagios
```

### What we have now

- Nagios Core 4.4.14 on mon01 with NRPE remote checks
- 10 hosts monitored: 6 cluster nodes + 4 infrastructure hosts
- Ping and SSH checks on all hosts
- 5 NRPE service checks on all 6 cluster nodes: CPU Load, Disk Usage,
  Swap Usage, Current Users, Total Processes
- Config split: `cluster.cfg` (hostgroup + hosts + NRPE services),
  `infra.cfg` (infrastructure hosts), `localhost.cfg` (mon01 itself),
  `commands.cfg` (includes check_nrpe command)

### Phase 3b addendum: Swapfiles and SSH tuning

**Add swap to all nodes:**

The VMs were provisioned without swap. Nagios check_swap correctly
flags 0 MB swap as CRITICAL. Add a 1 GB swapfile to every node:

```bash
ansible all -b -m shell -a "
  dd if=/dev/zero of=/swapfile bs=1M count=1024 &&
  chmod 600 /swapfile &&
  mkswap /swapfile &&
  swapon /swapfile &&
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
"
```

This creates the file, formats it as swap, activates it, and adds it to
`/etc/fstab` so it persists across reboots. Verify with:

```bash
ansible all -m shell -a "swapon --show"
```

Note: `df -hT` and `lsblk` do not show swap -- those show filesystems
and block devices. Swap is managed separately. Use `swapon --show` or
`free -h`.

**Fix SSH reverse DNS slowness:**

After clearing SSH host keys and rebuilding `/etc/hosts`, Ansible
becomes noticeably slow. The cause is sshd doing reverse DNS lookups on
every connection, timing out when the lookup fails. Disable it:

```bash
ansible all -b -m lineinfile -a \
  "path=/etc/ssh/sshd_config regexp='^#?UseDNS' line='UseDNS no'"
ansible all -b -m service -a "name=sshd state=reloaded"
```

This only skips a DNS lookup on the connecting IP's hostname. It does
not affect authentication, firewall rules, keys, or anything else.

### Next: Prometheus and Grafana

Nagios tells you "is something broken right now?" (threshold-based
alerting). Prometheus + Grafana gives you time-series metrics and
dashboards -- CPU over the last week, disk trending toward full, memory
pressure during a job run. The two complement each other. That's the
next phase.

## Lessons Learned

- Cloud-init's `manage_etc_hosts: true` will silently overwrite your
  `/etc/hosts` on reboot. Disable it early.
- Mounting NFS over `/home` is standard in production HPC, but it
  requires two things first: (1) copy SSH authorized_keys and keypairs
  into the NFS export before mounting, and (2) set the SELinux boolean
  `use_nfs_home_dirs` to `on` on every client node. Without the boolean,
  sshd silently refuses to read authorized_keys from NFS and you're
  locked out of every node. The only recovery is the Proxmox console.
- `qm guest exec` on the Proxmox host is blocked by the QEMU guest
  agent's default config inside the VM. Don't count on it for emergency
  recovery. Use the web console instead.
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
- `nagios-plugins-all` fails on minimal Rocky 9 because of missing perl
  dependencies. Install only the plugins you need individually.
- If your cloud-init template ships with nginx enabled, it will hold
  port 80 and block httpd from starting. Stop and disable nginx first.
- Nagios on Rocky 9 uses `/etc/nagios/objects/` for config files, not
  `/etc/nagios/conf.d/`. Always check `grep ^cfg_ /etc/nagios/nagios.cfg`
  to see where your install expects config.
- Always run `nagios -v /etc/nagios/nagios.cfg` before reloading. A
  syntax error in a config file will take down the whole Nagios daemon.
- **firewalld on nodes that never had it = instant SSH lockout.** When
  you install and enable firewalld on a node that was running without
  it, default rules kick in and SSH may not be in the default zone. You
  lose access immediately. Always add `--add-service=ssh --permanent`
  and reload before walking away from a fresh firewalld install.
- NRPE has two layers and both must match: (1) Nagios service checks on
  the server reference a command name, (2) NRPE on the monitored node
  must have that command defined in `/etc/nagios/nrpe.cfg`. If the name
  exists on one side but not the other, you get UNKNOWN.
- Rocky Linux's default nrpe.cfg only defines `check_users`,
  `check_load`, `check_hda1`, `check_zombie_procs`, and
  `check_total_procs`. Useful checks like `check_disk` and
  `check_swap` are NOT there by default -- you must add them yourself.
- `check_hda1` checks `/dev/hda1` specifically, which doesn't exist on
  VMs. Use `check_disk -p /` instead to check all mounted filesystems.
- VMs often ship with no swap. Nagios check_swap will correctly flag
  this as CRITICAL. Add a swapfile rather than suppressing the alert.
- `df` and `lsblk` don't show swap. Use `swapon --show` or `free -h`.
- SSH `UseDNS yes` (the default) causes reverse DNS lookups on every
  connection. In a lab where DNS can't resolve your IPs, this adds
  seconds of timeout per connection. Set `UseDNS no` in sshd_config.
