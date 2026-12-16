# RPM spec for the Native Edition portable bundle (deploy/native/optional).
#
# Layout (identical to the DEB):
#   /opt/harbor-transfer-portal                       application tree
#   /etc/harbor-transfer-portal/harbor-transfer-portal.env   runtime config (conffile)
#   /var/lib/harbor-transfer-portal                   persistent data (SQLite,
#                                                     secrets, staging, receipts, logs)
#
# The service runs the bundle launcher in foreground mode and points it at the
# persistent data dir via HTP_DATA_DIR, so data never lives in the replaceable
# /opt tree and survives upgrade and uninstall.
#
# Build (on an RPM build host, with the bundle staged as SOURCES payload):
#   rpmbuild -bb --define "portal_version 2.0.1" \
#     --define "service_unit /path/to/harbor-transfer-portal.service" \
#     harbor-transfer-portal.spec
#
# The service runs the bundle launcher in foreground mode; the package does not
# embed a second Python runtime.

%global _bundle_dir %{?_bundle_dir:%{_bundle_dir}%{!?_bundle_dir:%{_sourcedir}/harbor-transfer-portal-native-linux-x86_64}}
%{!?portal_version:%global portal_version 2.0.1}
%global app_root /opt/harbor-transfer-portal
%global data_root /var/lib/harbor-transfer-portal
%global conf_root /etc/harbor-transfer-portal
# Some build hosts do not load systemd-rpm-macros; provide the unit dir.
%{!?_unitdir:%global _unitdir /usr/lib/systemd/system}
# `%{?dist}` is empty on non-Red-Hat build hosts; keep the release stable.
%{!?dist:%global dist %{nil}}
# The payload is a prebuilt portable tree; there is nothing to strip.
%global __os_install_post %{nil}
%global debug_package %{nil}
# The bundle is a portable tree copied into /opt; rpm must not derive runtime
# dependencies from it (the embedded python-build-standalone CPython and its
# private libs are self-contained and must never be satisfied by system RPMs).
%global __requires_exclude_from ^%{app_root}/.*$
# Service unit template ships alongside the bundle (see deploy/native/optional/deb).
%{!?service_unit:%global service_unit %{_bundle_dir}/../deb/systemd/harbor-transfer-portal.service}

Name:           harbor-transfer-portal
Version:        %{portal_version}
Release:        1%{?dist}
Summary:        Offline container image and Helm chart transfer portal (Native Edition)
License:        Proprietary
URL:            https://github.com/askarahodov/Harbor-Transfer-Portal
Source0:        harbor-transfer-portal-native.tar.gz
BuildArch:      x86_64
Requires(pre):  shadow-utils
Requires:       systemd

%description
Harbor Transfer Portal Native Edition, installed from the self-contained
portable bundle. This RPM is an optional convenience for organisations that
prefer package-managed installation; the portable archive needs no install.

The application tree is installed under /opt/harbor-transfer-portal.
Persistent data (SQLite database, secrets, staging, receipts, logs) lives
under /var/lib/harbor-transfer-portal and is preserved across upgrades and
uninstall. Runtime configuration is read from
/etc/harbor-transfer-portal/harbor-transfer-portal.env.

%prep
%setup -q -c -T
tar -xzf %{SOURCE0}
# The bundle directory name is normalised by the caller; accept any single dir.
mv harbor-transfer-portal-native-* %{name}-%{version}

%build
# Payload is prebuilt; nothing to compile.

%install
mkdir -p %{buildroot}%{app_root}
cp -a %{name}-%{version}/. %{buildroot}%{app_root}/
# The bundle ships an empty data/ placeholder; persistent data lives elsewhere.
rm -rf %{buildroot}%{app_root}/data
mkdir -p %{buildroot}%{_unitdir} %{buildroot}%{conf_root} %{buildroot}%{data_root}
install -m 0644 %{service_unit} %{buildroot}%{_unitdir}/harbor-transfer-portal.service
cat > %{buildroot}%{conf_root}/harbor-transfer-portal.env <<'EOF'
# Runtime configuration for the systemd unit (HTP_BIND_HOST, HTP_PORT, ...).
# Persistent data lives under /var/lib/harbor-transfer-portal (HTP_DATA_DIR is
# set by the unit). Keep credentials out of this file; use the portal UI.
HTP_BIND_HOST=127.0.0.1
HTP_PORT=8000
EOF

%pre
getent group harbor-transfer-portal >/dev/null || groupadd -r harbor-transfer-portal
getent passwd harbor-transfer-portal >/dev/null || \
  useradd -r -g harbor-transfer-portal -d %{data_root} -s /sbin/nologin harbor-transfer-portal

%post
mkdir -p %{data_root}/database %{data_root}/secrets %{data_root}/packages \
  %{data_root}/incoming %{data_root}/outgoing %{data_root}/receipts \
  %{data_root}/tmp %{data_root}/logs %{data_root}/run
chown -R harbor-transfer-portal:harbor-transfer-portal %{data_root}
chmod 0750 %{data_root} %{data_root}/secrets
systemctl daemon-reload >/dev/null 2>&1 || :
systemctl enable --now harbor-transfer-portal.service >/dev/null 2>&1 || :

%preun
if [ "$1" -eq 0 ]; then
  systemctl --no-reload disable --now harbor-transfer-portal.service >/dev/null 2>&1 || :
fi

%postun
systemctl daemon-reload >/dev/null 2>&1 || :

%files
%dir %{app_root}
%attr(-,root,root) %{app_root}
%{_unitdir}/harbor-transfer-portal.service
%dir %{conf_root}
%config(noreplace) %{conf_root}/harbor-transfer-portal.env
# Persistent data is owned by the package but NOT removed on uninstall
# (%ghost keeps rpm aware of it without deleting user data).
# The service user is created in %pre; marking the data dir as owned by it
# makes rpm emit user()/group() Requires that cannot be satisfied before %pre
# runs. Keep %ghost without %attr and set ownership in %post instead.
%ghost %dir %{data_root}

%changelog
* Thu Dec 04 2026 Harbor Transfer Portal <noreply@example.invalid> - %{version}-1
- Optional RPM for Native Edition; unified /opt + /var/lib + /etc layout.
