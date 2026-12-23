# Cloudflare Infrastructure

Cloudflare Tunnel is the default ingress (ADR-0006); the static-IP path is in `docs/runbooks/tunnel-to-static-origin.md`. Platform DNS, tenant domains and custom hostnames come in R1/R3.

`cloudflared.yml` sends the hostnames it names to Caddy on the Edge VM, which decides what each one serves, and answers 404 for any other. A new hostname needs a rule there as well as a DNS route.

## Set up (operator, once)

1. Create a locally managed tunnel on the Edge VM with the pinned image (no cloudflared binary on the host). `IMG` is the `image:` value from `infra/compose/edge.compose.yaml`:
   ```
   install -d -o 65532 -g 65532 -m 0700 /root/cloudflared-login
   docker run --rm -it -v /root/cloudflared-login:/home/nonroot/.cloudflared "$IMG" tunnel login
   docker run --rm -it -v /root/cloudflared-login:/home/nonroot/.cloudflared "$IMG" tunnel create presence
   for h in edge-test.iamwaqargulzar.com console.iamwaqargulzar.com; do
     docker run --rm -v /root/cloudflared-login:/home/nonroot/.cloudflared "$IMG" tunnel route dns presence "$h"
   done
   install -D -o 65532 -g 65532 -m 0400 /root/cloudflared-login/<tunnel-id>.json /etc/presence/cloudflared-credentials.json
   rm -r /root/cloudflared-login
   ```
   The container runs as uid 65532 (`user:` in the compose file), so the credentials file is owned by that uid with mode 0400; a root-only file would stop the tunnel from starting. It never enters the repository, and removing the login folder deletes `cert.pem`.
2. DNS: the loop above routes only `edge-test.iamwaqargulzar.com` and `console.iamwaqargulzar.com` to the tunnel; no other hostname points at it in R0.
3. Cloudflare Access (ADR-0033 section 11): a self-hosted application on `console.iamwaqargulzar.com`, Google as the identity provider, a policy allowing only the invited email addresses, session length 24 h. The test hostname stays public. Put the team name and the application's AUD tag into the Edge VM's copy of `cloudflared.yml` (the `REPLACE-` values): cloudflared then refuses console requests without a valid Access token, even if the Access application is later removed.
4. A rate-limiting rule on the console hostname (Security → WAF), and "Always use HTTPS" on the zone.
5. If a Cloudflare API token is ever needed for automation, scope it to this zone's DNS and tunnel edit only and keep it out of the repository.

Check from outside the site with `infra/proxmox/scripts/verify.sh internet`.
