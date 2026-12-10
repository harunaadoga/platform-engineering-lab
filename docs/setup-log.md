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

## Still To Do

- [ ] Slurm installation and configuration
- [ ] MariaDB for Slurm accounting (slurm-ctrl01)
- [ ] slurmdbd and slurmctld on the controller
- [ ] slurmd on compute nodes
- [ ] Slurm client tools on login01 and mon01
- [ ] Job submission testing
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
