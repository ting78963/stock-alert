# Independent Linux VM deployment candidate (research only)

Do not install on Render, change main, or enable live Fugle/paper decisions.
Prepare one dedicated Linux service user/group named money-flow, private
/var/lib/money-flow and /var/lib/money-flow/backups directories (0700,
owned by that user), and a pinned checkout in /opt/money-flow. Keep the
checkout and virtual environment read-only to the service user. Install
Python and a reviewed, pinned Gunicorn release in /opt/money-flow/.venv.
The package has not been installed on Oracle yet.

Initialize once under that unprivileged user:
`/opt/money-flow/.venv/bin/python /opt/money-flow/research/money_flow_vm_v1.py init --db /var/lib/money-flow/research.sqlite`.
Create /etc/money-flow/service.env owned by root with mode 0600 and set
MONEY_FLOW_DB=/var/lib/money-flow/research.sqlite,
MONEY_FLOW_READ_BEARER to a unique strong random secret, and
MONEY_FLOW_INGEST_ENABLED=0. Never commit or print secrets.

Install the three adjacent systemd unit files with their existing filenames
after review, run daemon-reload and explicitly enable/start the API and
backup timer. The WSGI server listens on localhost only. Do not expose
8080, SQLite, or unprotected HTTP, or open public ingress without reviewing
network policy and setting up authenticated HTTPS. This is an API service,
not a deployed browser UI.

The daily backup runs at 17:30 Asia/Taipei (including non-trading days),
retains previous backups and stops on the default 5 GiB local backup
budget / 1 GiB disk reserve checks. These are proposed conservative
operating settings, not a measured production capacity. Checks before
and after copying are not a hard disk quota. No existing backups are
automatically deleted. Keep an encrypted verified copy off this VM
once a private destination, retention and cost are approved.

Before live activation: verify scope/cost, service start, localhost
authorized/unauthorized requests, restart, systemd timer and restore into
a fresh path. Review actual resource consumption and disk growth. Test
HTTPS and source-side delivery separately. Only then consider ingress,
collector, and paper decision activation under Issues #96/#99.
