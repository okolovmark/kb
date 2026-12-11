# The kb team server's units. kb-server (from the kb package) does the work; its config is
# /etc/kb-server/server.toml, written by hand on the box (server.toml.example, docs/server.md).
{ pkgs, lib, kb, ... }:
let
  postgresql = pkgs.postgresql_18;
  config = "/etc/kb-server/server.toml";
  kbServer = "${kb}/bin/kb-server --config ${config}";
  # read by kb-server init from server.toml too; the units need them before it runs
  stateDir = "/var/lib/kb-server";
  user = "postgres";
  tools = [ postgresql pkgs.openssl pkgs.nftables pkgs.util-linux pkgs.shadow pkgs.coreutils ];
  env = { KB_PG_BIN = "${postgresql}/bin"; };
  alertOnFailure = { OnFailure = "kb-alert@%n.service"; };
in
{
  nixpkgs.hostPlatform = "x86_64-linux";

  # psql and kb-server on the admin's PATH
  environment.systemPackages = [ kb postgresql ];

  systemd.services = {
    # as root: the system user, the data directory (initdb), TLS, postgresql.conf, pg_hba.conf,
    # the nftables rules and the kb_admin password; nothing that is already right is touched
    kb-postgresql-setup = {
      description = "kb server: data directory, TLS and configuration";
      wantedBy = [ "system-manager.target" ];
      before = [ "kb-postgresql.service" "kb-firewall.service" ];
      path = tools;
      environment = env;
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${kbServer} init";
      };
      unitConfig = alertOnFailure;
    };

    # PostgreSQL's port open to the configured networks only (an nftables table of its own,
    # beside whatever the host has; with ufw active, allow the port there too)
    kb-firewall = {
      description = "kb server: PostgreSQL's port for the configured networks only";
      wantedBy = [ "system-manager.target" ];
      requires = [ "kb-postgresql-setup.service" ];
      after = [ "kb-postgresql-setup.service" ];
      before = [ "kb-postgresql.service" ];
      path = tools;
      environment = env;
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        # nothing with firewall = false in server.toml (the network in front does it)
        ExecStart = "${kbServer} firewall";
        ExecStop = "${kbServer} firewall --off";
      };
      unitConfig = alertOnFailure;
    };

    kb-postgresql = {
      description = "kb server: PostgreSQL ${postgresql.version}";
      wantedBy = [ "system-manager.target" ];
      requires = [ "kb-postgresql-setup.service" ];
      after = [ "network.target" "kb-postgresql-setup.service" "kb-firewall.service" ];
      environment = env;
      serviceConfig = {
        Type = "notify";
        User = user;
        Group = user;
        ExecStart = "${postgresql}/bin/postgres -c config_file=${stateDir}/postgresql.conf";
        ExecReload = "${pkgs.coreutils}/bin/kill -HUP $MAINPID";
        KillMode = "mixed";
        KillSignal = "SIGINT";
        TimeoutSec = 300;
        Restart = "on-failure";
        RestartSec = 5;
        RuntimeDirectory = "kb-postgresql";
        RuntimeDirectoryMode = "0755";
        # no OOMScoreAdjust: an unprivileged container cannot lower it, and the unit would fail
      };
      unitConfig = alertOnFailure;
    };

    # kb_team and kb_admin, once PostgreSQL answers
    kb-postgresql-roles = {
      description = "kb server: the team and admin roles";
      # a switch restarts a changed unit, and this oneshot raced the target's start and was
      # killed (a false alert); it runs at boot, or by hand: systemctl restart kb-postgresql-roles
      restartIfChanged = false;
      wantedBy = [ "system-manager.target" ];
      requires = [ "kb-postgresql.service" ];
      after = [ "kb-postgresql.service" ];
      path = tools;
      environment = env;
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        User = user;
        ExecStart = "${kbServer} roles";
      };
      unitConfig = alertOnFailure;
    };

    kb-backup = {
      description = "kb server: nightly dumps of every kb database and the roles";
      # run by its timer only: a switch would start it (and kill it half-way)
      restartIfChanged = false;
      requires = [ "kb-postgresql.service" ];
      after = [ "kb-postgresql.service" ];
      path = tools;
      environment = env;
      serviceConfig = {
        Type = "oneshot";
        User = user;
        ExecStart = "${kbServer} backup";
      };
      unitConfig = alertOnFailure;
    };

    # PostgreSQL answers, disk, last backup, certificate; posts when what is wrong changes
    kb-check = {
      description = "kb server: health check";
      restartIfChanged = false;
      # the timer fires at once on the first activation: not before the user it runs as exists
      after = [ "kb-postgresql-setup.service" ];
      path = tools;
      environment = env;
      serviceConfig = {
        Type = "oneshot";
        User = user;
        ExecStart = "${kbServer} check";
        SuccessExitStatus = "0 1";
      };
    };

    # OnFailure of the units above: a unit that failed is posted at once
    "kb-alert@" = {
      description = "kb server: alert that %i failed";
      environment = env;
      serviceConfig = {
        Type = "oneshot";
        # a user of its own, which always exists: a failed setup may not have made postgres yet
        DynamicUser = true;
        ExecStart = "${kbServer} alert 'unit %i failed'";
      };
    };
  };

  systemd.timers = {
    # armed on activation (system-manager.target) and at every boot (timers.target)
    kb-backup = {
      description = "kb server: nightly backup";
      wantedBy = [ "system-manager.target" "timers.target" ];
      timerConfig = {
        OnCalendar = "*-*-* 02:30:00";
        RandomizedDelaySec = "10m";
        Persistent = true;
      };
    };
    kb-check = {
      description = "kb server: health check every 5 minutes";
      wantedBy = [ "system-manager.target" "timers.target" ];
      timerConfig = {
        OnBootSec = "3m";
        OnUnitActiveSec = "5m";
      };
    };
  };
}
