# Reverse SSH Tunnel Setup Runbook

This runbook provides guidance in setting up a reverse SSH tunnel from the
user's local machine to a GCP Bastion VM. This allows the Database Migration
Service (DMS) to reach a local or private database for POC purposes.

## Step 1: Verify Local Connectivity

Ask the user for the local host and port they use to reach the database from
their local machine (e.g., `localhost:5432`, `192.168.1.100:3306`). Once
provided, use your command execution tools to verify connectivity from the local
environment by running:

```bash
nc -zv <local_db_host> <local_db_port>
```

If the command fails, inform the user and troubleshoot. Do not proceed until you
have confirmed the database is reachable from the local machine.

## Step 2: Provision Bastion VM & Establish Tunnel

Check if `gcloud` is available in the local environment (e.g., by running `which
gcloud`).

Whichever option you use:

-   Create the Bastion VM in the migration region, in the VPC where the Network
    Attachment will be created, and suffix every resource name with the session
    ID so that sessions don't collide.
-   Restrict the firewall rule that lets DMS reach the Bastion VM to the range
    of the subnet the Network Attachment uses. The Bastion VM listens on all
    interfaces (`GatewayPorts yes`), so an unrestricted rule exposes the source
    database to the whole VPC, or to the internet in Option B.

### Option A: `gcloud` is available (Preferred)

1.  **Provision Bastion VM:** You must provision a small Bastion VM without a
    public IP. Use your file reading tools to inspect the provided examples, and
    then execute the necessary commands to provision the infrastructure:
    -   Terraform:
        `<plugin_root_path>/skills/create-migration/references/infrastructure-discoverer/reverse-ssh-tunnel/terraform/reverse_ssh_tunnel.tf`
    -   gcloud:
        `<plugin_root_path>/skills/create-migration/references/infrastructure-discoverer/reverse-ssh-tunnel/gcloud/reverse_ssh_tunnel.sh`
        *(Ensure the firewall rules allow Identity-Aware Proxy (IAP) access: TCP
        port 22 from `35.235.240.0/20`, and that the startup script enables
        `GatewayPorts yes` in `sshd_config`)*
2.  **Check access:** The identity that `gcloud` uses on the local machine needs
    `roles/iap.tunnelResourceAccessor` and `roles/compute.osLogin` on the
    project, and `roles/iam.serviceAccountUser` on the Bastion VM's service
    account. Accounts from another organization additionally need
    `roles/compute.osLoginExternalUser` on the project's organization.
3.  **Wait for the Bastion VM:** Wait until its startup script has finished
    (e.g., `gcloud compute instances get-serial-port-output <bastion_vm_name>`
    shows `Finished google-startup-scripts.service`). Connecting earlier either
    fails with IAP error `4003: failed to connect to backend` because sshd is
    not up yet, or opens the tunnel before `GatewayPorts yes` is applied, so it
    only listens on `127.0.0.1`. If you still get `4003` after the startup
    script has finished, retry a few times with a short backoff before you
    investigate firewall rules.
4.  **Establish Tunnel:** Use your command execution tools to establish the
    reverse SSH tunnel using IAP:

    ```bash
    gcloud compute ssh <bastion_vm_name> \
        --project=<project_id> \
        --zone=<zone> \
        --tunnel-through-iap \
        --quiet \
        -- -f -N \
        -o ExitOnForwardFailure=yes \
        -o ServerAliveInterval=30 \
        -o ServerAliveCountMax=3 \
        -R 0.0.0.0:<bastion_port>:<local_db_host>:<local_db_port> \
        > /tmp/reverse-ssh-tunnel.log 2>&1 < /dev/null
    ```

    *(e.g., `-R 0.0.0.0:5432:localhost:5432`).* `-f` sends SSH to the background
    once the tunnel is up. The redirects are required: the background process
    otherwise keeps your command's output open and your command execution tool
    hangs. `ExitOnForwardFailure` makes the command fail instead of
    backgrounding a session without the tunnel, and the keepalive options detect
    a dead connection.

5.  **Verify the Tunnel:** Confirm that the Bastion VM listens on all
    interfaces:

    ```bash
    gcloud compute ssh <bastion_vm_name> \
        --project=<project_id> \
        --zone=<zone> \
        --tunnel-through-iap \
        --quiet \
        --command="ss -ltn 'sport = :<bastion_port>'"
    ```

    The output must contain `0.0.0.0:<bastion_port>`. If it shows only
    `127.0.0.1:<bastion_port>`, `GatewayPorts yes` was not applied: kill the
    local SSH process, fix `sshd_config`, restart sshd and establish the tunnel
    again. Editing `sshd_config` needs sudo on the Bastion VM, which requires
    `roles/compute.osAdminLogin`.

### Option B: `gcloud` is NOT available

1.  **Provision Bastion VM:** You must provision a Bastion VM **with** a public
    IP.
    -   Use your file reading tools to inspect the provided examples for a
        public Bastion VM, and then execute the necessary commands to provision
        the infrastructure:
        -   Terraform:
            `<plugin_root_path>/skills/create-migration/references/infrastructure-discoverer/reverse-ssh-tunnel/terraform/reverse_ssh_tunnel_public_ip.tf`
        -   gcloud:
            `<plugin_root_path>/skills/create-migration/references/infrastructure-discoverer/reverse-ssh-tunnel/gcloud/reverse_ssh_tunnel_public_ip.sh`
2.  **Establish Tunnel:** Once the startup script has finished (see Option A),
    execute standard SSH to establish the tunnel in the background:

    ```bash
    ssh -i <path_to_private_key> <username>@<bastion_public_ip> \
        -f -N \
        -o ExitOnForwardFailure=yes \
        -o ServerAliveInterval=30 \
        -o ServerAliveCountMax=3 \
        -R 0.0.0.0:<bastion_port>:<local_db_host>:<local_db_port> \
        > /tmp/reverse-ssh-tunnel.log 2>&1 < /dev/null
    ```

3.  **Verify the Tunnel:** Run `ss -ltn 'sport = :<bastion_port>'` on the
    Bastion VM over SSH and check for `0.0.0.0:<bastion_port>` (see Option A).

## Step 3: Use Bastion for DMS

Once the tunnel is successfully established, DMS must be configured to connect
to the **internal IP** of the Bastion VM on the port opened by the tunnel
(`<bastion_port>`). Return to the main discovery flow, outputting the Bastion
VM's internal IP and `<bastion_port>` as the discovered source database
connection details.

The tunnel lives only as long as the local SSH process. A Connectivity Test only
checks the network path to the Bastion VM and passes even when the tunnel is
down. If DMS later fails to connect to the source, first check that the SSH
process is still running on the local machine (e.g., `pgrep -af "ssh.*-R"`) and
establish the tunnel again if it is not.
