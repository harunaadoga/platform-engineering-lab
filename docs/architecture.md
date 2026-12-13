# Cluster Architecture

## Topology

```
                        ┌─────────────────┐
                        │   Proxmox Host  │
                        │  pve01.gida.lab │
                        │   Dell T1700    │
                        └────────┬────────┘
                                 │
                    ┌────────────┴────────────┐
                    │   Bridge (vmbr0)        │
                    │   LAN / DHCP            │
                    └────────────┬────────────┘
         ┌──────────┬──────┬────┴────┬──────┬──────────┐
         │          │      │         │      │          │
    ┌────┴────┐ ┌───┴───┐ ┌┴───────┐ ┌┴────┐ ┌┴──────┐ ┌┴───────┐
    │ mon01   │ │slurm- │ │compute │ │comp-│ │login  │ │ nfs01  │
    │         │ │ctrl01 │ │  01    │ │ute02│ │  01   │ │        │
    │Promethe-│ │slurmct│ │slurmd  │ │slurm│ │submit │ │NFS     │
    │us       │ │ld     │ │        │ │d    │ │node   │ │server  │
    │Grafana  │ │slurm- │ │        │ │     │ │       │ │/export │
    │         │ │dbd    │ │        │ │     │ │       │ │  /home │
    │         │ │MariaDB│ │        │ │     │ │       │ │  /scra-│
    │         │ │       │ │        │ │     │ │       │ │  tch   │
    └─────────┘ └───────┘ └────────┘ └─────┘ └───────┘ └────────┘
```

## Nodes

| Node | Role | vCPUs | RAM | Disk | Purpose |
|------|------|-------|-----|------|---------|
| mon01 | Monitoring | 2 | 3 GB | 30 GB | Nagios Core, Prometheus, Grafana |
| slurm-ctrl01 | Controller | 2 | 4 GB | 40 GB | slurmctld, slurmdbd, MariaDB |
| compute01 | Compute | 2 | 2 GB | 20 GB | slurmd worker |
| compute02 | Compute | 2 | 2 GB | 20 GB | slurmd worker |
| login01 | Login | 2 | 2 GB | 20 GB | User-facing submit node |
| nfs01 | Storage | 2 | 2 GB | 30 GB | NFS server for shared filesystems |

Total: 12 vCPUs, 15 GB RAM across 6 VMs on a single Proxmox host.

## Network

All VMs sit on a single flat bridge (`vmbr0`) with DHCP from the home
router. DNS is handled via `/etc/hosts` on every node (cloud-init's
`manage_etc_hosts` is disabled so entries persist across reboots).

The domain is `gida.lab`. Every host uses its FQDN
(`<hostname>.gida.lab`) in `/etc/hosts` and in monitoring.

### Full network inventory

| Host | FQDN | IP | Role |
|------|------|----|------|
| pve01 | pve01.gida.lab | 192.168.0.50 | Proxmox hypervisor |
| m1 | m1.gida.lab | 192.168.0.3 | Mac workstation (Ansible control) |
| gida-16g | gida-16g.gida.lab | 192.168.0.56 | Homelab server (Ubuntu) |
| ts-router | ts-router.gida.lab | 192.168.0.59 | Tailscale router VM |
| mon01 | mon01.gida.lab | 192.168.0.38 | Nagios monitoring server |
| slurm-ctrl01 | slurm-ctrl01.gida.lab | 192.168.0.39 | Slurm controller + MariaDB |
| compute01 | compute01.gida.lab | 192.168.0.40 | Slurm compute node |
| compute02 | compute02.gida.lab | 192.168.0.41 | Slurm compute node |
| nfs01 | nfs01.gida.lab | 192.168.0.60 | NFS server |
| login01 | login01.gida.lab | 192.168.0.61 | User-facing submit node |

All 10 hosts are monitored by Nagios on mon01. Every host's
`/etc/hosts` contains entries for all other hosts.

## Shared Filesystems

NFS server (`nfs01`) exports two directories:

- `/export/home` - shared user home directories
- `/export/scratch` - shared scratch space for job data

Client nodes mount these at `/nfs/home` and `/nfs/scratch`. The mounts
use the `_netdev` option in fstab so they wait for the network before
attempting to mount.

Home directories are intentionally **not** mounted over `/home` to avoid
breaking SSH key access and cloud-init-managed user accounts.

## Authentication

Munge provides shared-secret authentication across all 6 nodes. The key
is generated on the controller and distributed to every node. Chrony
keeps clocks synchronised, which Munge requires (120-second tolerance).

## Ansible Inventory Groups

```
rocky_hosts
├── monitoring
│   └── mon01
└── slurm_cluster
    ├── slurm_control
    │   └── slurm-ctrl01
    ├── compute
    │   ├── compute01
    │   └── compute02
    ├── login_nodes
    │   └── login01
    └── storage
        └── nfs01
```
