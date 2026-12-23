# Contrôleur de domaine Active Directory jetable (Samba AD DC) pour tests/test_ad_real.py. Jamais en production.
#   docker build -t theia-essai-samba-ad:local tests/fixtures/samba-ad
FROM debian:trixie-slim
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends samba-ad-dc samba-ad-provision samba-dsdb-modules samba-vfs-modules winbind krb5-user python3-samba ldb-tools ldap-utils attr >/dev/null && rm -rf /var/lib/apt/lists/* /etc/samba/smb.conf
