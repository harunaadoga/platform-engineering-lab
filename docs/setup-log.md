# Setup Log

What has been done so far, roughly in order. This gets updated as the
build progresses.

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

**NFS shared filesystems**

The NFS server runs on `nfs01`:

- Server exports `/export/home` and `/export/scratch` to the local
  subnet
- Export options: `rw,sync,no_subtree_check,no_root_squash`

Client nodes mount at `/nfs/home` and `/nfs/scratch` via fstab entries
with `_netdev`.

Do **not** mount NFS over `/home`. The `rocky` user's home directory,
SSH authorized_keys, and Ansible's temp directory all live under
`/home/rocky`. Mounting NFS over `/home` buries the authorized_keys
file, locks out SSH access on every client node, and requires console
recovery on each VM individually.

**Slurm installation**

System users were created with fixed UIDs to avoid inconsistency across
nodes (a gotcha when dnf assigns system UIDs from each node's own pool):

- `slurm` user/group: uid/gid 64030
- `munge` user/group: uid/gid 64031

Packages installed via EPEL (version 22.05.11-2.el9):

- `slurm` on all nodes
- `slurm-slurmd` on compute nodes
- `slurm-slurmctld` and `slurm-slurmdbd` on the controller
- `mariadb-server` on the controller

Note: login01 and nfs01 were missing the EPEL repo. Had to install
`epel-release` on those two before Slurm packages would install.

**MariaDB and slurmdbd**

MariaDB runs on slurm-ctrl01. A `slurm_acct_db` database was created
with a local `slurm` MySQL user. `slurmdbd.conf` is mode 0600 owned by
`slurm:slurm` (contains the DB password, never committed to git).

slurmdbd started and enabled on the controller.

**slurm.conf and cluster bring-up**

`slurm.conf` deployed identically to all 6 nodes. Key settings:

- ClusterName: gida
- Scheduler: backfill
- Select: cons_tres
- Accounting: via slurmdbd on the controller
- Nodes: compute01 and compute02, 2 CPUs, 1600MB each
- Partition: batch (both compute nodes, default)

RealMemory was initially set to 1800 but Slurm drained the nodes
because actual available memory was lower (1707MB reported). Reduced
to 1600 to leave headroom for the OS.

Spool directories: `/var/spool/slurmctld` on the controller,
`/var/spool/slurmd` on compute nodes.

**Firewall**

Rocky 9 runs firewalld by default. Slurm ports had to be opened:

- 6817/tcp (slurmctld)
- 6818/tcp (slurmd)

Without these, slurmctld couldn't reach the compute daemons and nodes
stayed in `unk*` (unknown, not responding) state.

login01 and nfs01 don't have firewalld installed, so no rules were
needed there.

**Job testing**

Single-node and multi-node jobs tested from login01:

```bash
srun hostname           # ran on compute01
srun -N2 hostname       # ran on both compute01 and compute02
```

Both returned successfully.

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
- Not all nodes may have the same packages. login01 and nfs01 were
  missing EPEL (and firewalld). Check before assuming `ansible all`
  will just work.
