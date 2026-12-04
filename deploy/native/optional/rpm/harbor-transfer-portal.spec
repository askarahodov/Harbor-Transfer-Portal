# OPTIONAL TEMPLATE - untested. RPM spec that installs an already-built portable
# bundle under /opt and registers a systemd service. This is NOT the primary
# Linux artifact; the portable bundle (deploy/native/build-portable.sh) is.
#
# Build (on an RPM build host, with the bundle staged as SOURCES payload):
#   rpmbuild -bb --define "_bundle_dir /path/to/harbor-transfer-portal-native-linux-x86_64" \
#     --define "portal_version 1.1.4" harbor-transfer-portal.spec
#
# The service runs the bundle launcher in foreground mode; the package does not
# embed a second Python runtime.

%global _bundle_dir %{?_bundle_dir:%{_bundle_dir}%{!?_bundle_dir:%{_sourcedir}/harbor-transfer-portal-native-linux-x86_64}}
%{!?portal_version:%global portal_version 1.1.4}
# Some build hosts do not load systemd-rpm-macros; provide the unit dir.
%{!?_unitdir:%global _unitdir /usr/lib/systemd/system}
# The payload is a prebuilt portable tree; there is nothing to strip.
%global __os_install_post %{nil}
%global debug_package %{nil}
# The bundle is a portable tree copied into /usr/lib; rpm must not derive
# runtime dependencies from it (the embedded Python and its libs are private,
# and a Python venv records absolute interpreter paths as file deps).
%global __requires_exclude_from ^%{_prefix}/lib/harbor-transfer-portal/.*$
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

%prep
%setup -q -c -T
tar -xzf %{SOURCE0}
mv harbor-transfer-portal-native-linux-x86_64 %{name}-%{version}

%build
# Payload is prebuilt; nothing to compile.

%install
mkdir -p %{buildroot}%{_prefix}/lib/harbor-transfer-portal
cp -a %{name}-%{version}/. %{buildroot}%{_prefix}/lib/harbor-transfer-portal/
mkdir -p %{buildroot}%{_unitdir}
install -m 0644 %{service_unit} %{buildroot}%{_unitdir}/harbor-transfer-portal.service
mkdir -p %{buildroot}%{_sysconfdir}/sysconfig
cat > %{buildroot}%{_sysconfdir}/sysconfig/harbor-transfer-portal <<'EOF'
# Runtime configuration for the systemd unit. Keep credentials out of this file;
# use the portal UI or data/secrets instead.
HTP_BIND_HOST=127.0.0.1
HTP_PORT=8000
EOF

%pre
getent group harbor-transfer-portal >/dev/null || groupadd -r harbor-transfer-portal
getent passwd harbor-transfer-portal >/dev/null || \
  useradd -r -g harbor-transfer-portal -d /opt/harbor-transfer-portal -s /sbin/nologin harbor-transfer-portal

%post
systemctl daemon-reload || :
systemctl enable --now harbor-transfer-portal.service || :

%preun
if [ "$1" -eq 0 ]; then
  systemctl --no-reload disable --now harbor-transfer-portal.service || :
fi

%postun
systemctl daemon-reload || :

%files
%attr(0755,root,root) %{_prefix}/lib/harbor-transfer-portal
%{_unitdir}/harbor-transfer-portal.service
%config(noreplace) %{_sysconfdir}/sysconfig/harbor-transfer-portal

%changelog
* Wed Dec 03 2026 Harbor Transfer Portal <noreply@example.invalid> - %{version}-1
- Optional RPM template for Native Edition portable bundle.
