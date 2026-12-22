"""CLI subcommand registration for `hiro device` identity and remote slot management."""
from __future__ import annotations

import argparse
import getpass
import shutil
from pathlib import Path

from .device_admin import (
    DEVICE_FILE,
    _mask_identifier,
    classify_guid_shape,
    export_device,
    import_device_dir,
    list_devices,
    list_remote_device_slots,
    remove_device,
    remove_remote_device_slot,
    show_device,
    verify_device,
)
from .errors import ConfigError
from .log import emit_action_output, get_logger, print_json
from .runtime import Runtime

DEFAULT_STATE = Path("state")
_log = get_logger("device")

def _resolve_target(args) -> str:
    explicit = getattr(args, "directory", None)
    return explicit if explicit else args.state

def _device_new(args) -> int:
    runtime = Runtime.create(
        args.state,
        proxy=args.proxy,
        cafile=args.cacert,
        insecure=args.insecure,
    )
    storefront = getattr(args, "storefront", None)
    if storefront:
        profile = runtime.provision_device(
            args.username, start_url=args.start_url, storefront=storefront,
        )
    else:
        profile = runtime.provision_device(args.username, start_url=args.start_url)
    payload = {
        "android_id": profile.android_id,
        "guid": profile.guid,
        "storefront": profile.storefront,
        "state": str(runtime.state_dir),
    }
    guid_shape = classify_guid_shape(profile.guid)
    guid_preview = _mask_identifier(profile.guid)
    emit_action_output(
        args,
        payload,
        f"device new: state={runtime.state_dir} | storefront={profile.storefront} | android_id={profile.android_id} | guid={guid_shape} ({guid_preview})",
    )
    return 0

def _device_import(args) -> int:
    src = Path(args.directory).expanduser()
    is_hiro_dir = src.is_dir() and (src / DEVICE_FILE).is_file()
    # Preserve existing runtime.import_device path for reference/missing directories.
    if not is_hiro_dir:
        runtime = Runtime.create(
            args.state,
            proxy=args.proxy,
            cafile=args.cacert,
            insecure=args.insecure,
        )
        storefront = args.storefront or "143441-1,29"
        profile = runtime.import_device(args.directory, args.name, storefront=storefront)
        payload = {
            "guid": profile.guid,
            "storefront": profile.storefront,
            "profile": hex(profile.state.profile),
            "state": str(runtime.state_dir),
        }
        guid_shape = classify_guid_shape(profile.guid)
        guid_preview = _mask_identifier(profile.guid)
        emit_action_output(
            args,
            payload,
            f"device import: state={runtime.state_dir} | storefront={profile.storefront} | profile={hex(profile.state.profile)} | guid={guid_shape} ({guid_preview})",
        )
        return 0

    result = import_device_dir(
        args.directory,
        args.state,
        adi_name=args.name,
        storefront=args.storefront,
        overwrite=getattr(args, "overwrite", False),
    )
    emit_action_output(
        args,
        result,
        f"device import: state={result.get('state')} | layout={result.get('source_layout')} | storefront={result.get('storefront')} | profile={result.get('profile')} | guid={result.get('guid_shape')} | verified={'yes' if result.get('verified') else 'no'}",
    )
    return 0


def _device_migrate_wrapper(args) -> int:
    from .wrapper_migrate import migrate_wrapper
    result = migrate_wrapper(args.directory, args.state, overwrite=args.overwrite)
    for warning in result["warnings"]:
        _log.warning(warning)
    emit_action_output(
        args, result,
        "device migrate-wrapper: verified=yes | precheck=active (source=session) | subscriptionStatus=inferred",
    )
    return 0

def _device_list(args) -> int:
    root = _resolve_target(args)
    devices = list_devices(root)
    print_json({"state_root": str(root), "count": len(devices), "devices": devices})
    return 0

def _device_show(args) -> int:
    summary = show_device(_resolve_target(args))
    print_json(summary)
    return 0

def _device_verify(args) -> int:
    result = verify_device(_resolve_target(args), adi_name=getattr(args, "name", None))
    print_json(result)
    return 0 if result["ok"] else 1

def _device_export(args) -> int:
    result = export_device(
        args.state,
        args.dest,
        include_sessions=getattr(args, "include_sessions", False),
        overwrite=getattr(args, "overwrite", False),
    )
    print_json(result)
    return 0

def _device_remove(args) -> int:
    result = remove_device(_resolve_target(args), yes=getattr(args, "yes", False))
    emit_action_output(
        args,
        result,
        f"device remove: removed={result.get('removed')} | backup={result.get('backup')} | files={result.get('files_backed_up')}",
    )
    return 0

def _device_restore_backup(args) -> int:
    """Restore device.json from the newest device.json.bak-* backup in the device directory."""
    directory = Path(_resolve_target(args)).expanduser()
    device = directory / DEVICE_FILE
    backups = sorted(directory.glob(DEVICE_FILE + ".bak-*"))
    if not backups:
        raise ConfigError(f"no {DEVICE_FILE} backup found under {directory}")
    source = backups[-1]
    shutil.copyfile(source, device)
    payload = {"restored": str(device), "from": source.name, "state": str(directory)}
    emit_action_output(args, payload, f"device restore-backup: restored {device} from {source.name}")
    return 0

def register_device_commands(
    subparsers,
    *,
    default_state: Path | str = DEFAULT_STATE,
) -> argparse.ArgumentParser:
    """Register the `device` command group on an argparse subparsers action."""
    state_default = str(default_state)
    device = subparsers.add_parser("device", help="Manage device identities and ADI state directories.")
    device_sub = device.add_subparsers(dest="device_command", required=True)

    device_new = device_sub.add_parser("new", help="Provision a new device identity for an account.")
    device_new.add_argument("--username", required=True, help="Account username or email address.")
    device_new.add_argument("--state", default=state_default, help="Device state directory.")
    device_new.add_argument("--start-url", help="Override the provisioning start endpoint.")
    device_new.add_argument("--storefront", help="Override storefront (defaults to account storefront or 143441-1,29).")
    device_new.add_argument("--proxy", help="HTTP/HTTPS proxy URL.")
    device_new.add_argument("--cacert", help="Custom CA certificate bundle path.")
    device_new.add_argument("--insecure", action="store_true", help="Disable TLS certificate verification.")
    device_new.set_defaults(func=_device_new)

    device_import = device_sub.add_parser(
        "import",
        help="Import a reference ADI state directory or a Hiro device directory.",
    )
    device_import.add_argument("directory", help="Source device or ADI state directory.")
    device_import.add_argument("--name", default="adi.pb", help="ADI state filename (default: adi.pb).")
    device_import.add_argument(
        "--storefront",
        default=None,
        help="Override storefront (defaults to source storefront or 143441-1,29 for reference dirs).",
    )
    device_import.add_argument("--state", default=state_default, help="Target device state directory.")
    device_import.add_argument("--overwrite", action="store_true", help="Overwrite existing target files.")
    device_import.add_argument("--proxy", help="HTTP/HTTPS proxy URL.")
    device_import.add_argument("--cacert", help="Custom CA certificate bundle path.")
    device_import.add_argument("--insecure", action="store_true", help="Disable TLS certificate verification.")
    device_import.set_defaults(func=_device_import)

    device_migrate = device_sub.add_parser("migrate-wrapper", help="Migrate a complete wrapper data directory into Hiro state.")
    device_migrate.add_argument("directory", help="Complete wrapper data directory.")
    device_migrate.add_argument("--state", default=state_default, help="Target Hiro state directory.")
    device_migrate.add_argument("--overwrite", action="store_true", help="Replace an existing target state directory.")
    device_migrate.set_defaults(func=_device_migrate_wrapper)

    device_list = device_sub.add_parser("list", help="List device directories under a state root.")
    device_list.add_argument("directory", nargs="?", default=None, help="Optional state root directory.")
    device_list.add_argument("--state", default=state_default, help="Default state directory.")
    device_list.set_defaults(func=_device_list)

    device_show = device_sub.add_parser("show", help="Show a sanitized summary of a device directory.")
    device_show.add_argument("directory", nargs="?", default=None, help="Optional device directory.")
    device_show.add_argument("--state", default=state_default, help="Default device directory.")
    device_show.set_defaults(func=_device_show)

    device_verify = device_sub.add_parser("verify", help="Verify device identity and adi.pb integrity.")
    device_verify.add_argument("directory", nargs="?", default=None, help="Optional device directory.")
    device_verify.add_argument("--state", default=state_default, help="Default device directory.")
    device_verify.add_argument("--name", default=None, help="Explicit adi*.pb filename to check.")
    device_verify.set_defaults(func=_device_verify)

    device_export = device_sub.add_parser("export", help="Export device identity files to a directory.")
    device_export.add_argument("dest", help="Destination directory for exported files.")
    device_export.add_argument("--state", default=state_default, help="Source device state directory.")
    device_export.add_argument("--include-sessions", action="store_true", help="Include saved session files.")
    device_export.add_argument("--overwrite", action="store_true", help="Overwrite existing destination files.")
    device_export.set_defaults(func=_device_export)

    device_remove = device_sub.add_parser(
        "remove",
        help="Back up a device directory to <dir>.removed-<ts> and remove it (requires --yes).",
    )
    device_remove.add_argument("directory", nargs="?", default=None, help="Optional device directory.")
    device_remove.add_argument("--state", default=state_default, help="Default device directory.")
    device_remove.add_argument("--yes", action="store_true", help="Confirm removal after backup.")
    device_remove.set_defaults(func=_device_remove)

    device_restore = device_sub.add_parser(
        "restore-backup",
        help="Restore device.json from the newest device.json.bak-* backup.",
    )
    device_restore.add_argument("directory", nargs="?", default=None, help="Optional device directory.")
    device_restore.add_argument("--state", default=state_default, help="Default device directory.")
    device_restore.set_defaults(func=_device_restore_backup)

    device_slots = device_sub.add_parser(
        "slots",
        help="List remote device slots bound to the account (diagnose/resolve 3058 slot limit).",
    )
    _add_remote_slot_arguments(device_slots, state_default=state_default)
    device_slots.add_argument(
        "--full-guid",
        action="store_true",
        help="Include full remote slot GUIDs in output (masked preview by default).",
    )
    device_slots.set_defaults(func=_device_slots)

    device_unbind = device_sub.add_parser(
        "unbind",
        help="Unbind a remote account device slot (requires --remote and --yes, or --dry-run).",
    )
    _add_remote_slot_arguments(device_unbind, state_default=state_default)
    device_unbind.add_argument(
        "--remote",
        action="store_true",
        help="Confirm targeting a remote account device slot.",
    )
    device_unbind.add_argument(
        "--guid",
        default=None,
        help="Target remote slot GUID (exact match or unique prefix >=6 chars).",
    )
    device_unbind.add_argument(
        "--index",
        type=int,
        default=None,
        help="Target 1-based slot index from `hiro device slots`.",
    )
    device_unbind.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview the matched remote slot without removing it.",
    )
    device_unbind.add_argument(
        "--yes",
        action="store_true",
        help="Confirm irreversible remote slot unbinding.",
    )
    device_unbind.set_defaults(func=_device_unbind)

    return device

def _read_password_argument(email: str | None, password_file: str | None) -> str | None:
    if not email:
        if password_file:
            raise ConfigError("--password-file requires --email")
        return None
    if password_file:
        target = Path(password_file).expanduser()
        if not target.is_file():
            raise ConfigError(f"password file not found: {password_file}")
        text = target.read_text(encoding="utf-8").strip()
        if not text:
            raise ConfigError(f"password file is empty: {password_file}")
        return text
    return getpass.getpass("Password: ")

def _make_two_factor_callback(spec: str | None):
    if spec is None:
        return None
    clean = spec.strip()
    if clean.startswith("file:"):
        path = Path(clean[5:]).expanduser()
        def _from_file() -> str:
            if not path.is_file():
                raise ConfigError(f"two-factor file not found: {path}")
            return path.read_text(encoding="utf-8").strip()
        return _from_file
    if clean:
        return lambda: clean
    return lambda: input("Two-factor code: ").strip()

def _add_remote_slot_arguments(parser: argparse.ArgumentParser, *, state_default: str) -> None:
    parser.add_argument("--state", default=state_default, help=f"Device state directory (default: {state_default}).")
    parser.add_argument("--store-state", default=None, help="Optional store device directory (device.json for AMD/SAP).")
    parser.add_argument("--session", default=None, help="Saved session.json path (default: <state>/session.json).")
    parser.add_argument("--email", default=None, help="Optional account email for fresh in-memory direct sign-in.")
    parser.add_argument("--password-file", default=None, help="Read account password from file (used with --email; never cached).")
    parser.add_argument("--two-factor", default=None, help="Optional 2FA code or file:<path> (used with --email).")
    parser.add_argument("--pod", default=None, help="Override store pod number (auto-detected from session cookies).")
    parser.add_argument("--bag-url", default=None, help="Override store bag URL.")
    parser.add_argument("--no-sap", action="store_true", help="Skip SAP handshake when using an existing session file.")
    parser.add_argument("--proxy", default=None, help="HTTP/HTTPS proxy URL.")
    parser.add_argument("--cacert", default=None, help="Custom CA certificate bundle path.")
    parser.add_argument("--insecure", action="store_true", help="Disable TLS certificate verification.")
    parser.add_argument("--timeout", type=float, default=25.0, help="HTTP timeout in seconds (default: 25).")
    parser.add_argument("--retries", type=int, default=1, help="HTTP retry count (default: 1).")

def _device_slots(args) -> int:
    password = _read_password_argument(args.email, args.password_file)
    two_factor = _make_two_factor_callback(args.two_factor)
    result = list_remote_device_slots(
        session_path=args.session,
        state=args.state,
        store_state=args.store_state,
        email=args.email,
        password=password,
        two_factor=two_factor,
        pod=args.pod,
        bag_url=args.bag_url,
        full_guid=bool(args.full_guid),
        use_sap=not bool(args.no_sap),
        proxy=args.proxy,
        cafile=args.cacert,
        insecure=bool(args.insecure),
        timeout=float(args.timeout),
        retries=int(args.retries),
    )
    print_json(result)
    return 0

def _device_unbind(args) -> int:
    password = _read_password_argument(args.email, args.password_file)
    two_factor = _make_two_factor_callback(args.two_factor)
    result = remove_remote_device_slot(
        guid=args.guid,
        slot_index=args.index,
        remote=bool(args.remote),
        yes=bool(args.yes),
        dry_run=bool(args.dry_run),
        session_path=args.session,
        state=args.state,
        store_state=args.store_state,
        email=args.email,
        password=password,
        two_factor=two_factor,
        pod=args.pod,
        bag_url=args.bag_url,
        use_sap=not bool(args.no_sap),
        proxy=args.proxy,
        cafile=args.cacert,
        insecure=bool(args.insecure),
        timeout=float(args.timeout),
        retries=int(args.retries),
    )
    if bool(args.dry_run):
        print_json(result)
    else:
        raw_target = result.get("target")
        target: dict[str, object] = raw_target if isinstance(raw_target, dict) else {}
        label = target.get("device_name") or target.get("guid_preview") or "unknown"
        shape = target.get("guid_shape") or ""
        target_str = f"{label} ({shape})" if shape else str(label)
        emit_action_output(
            args,
            result,
            f"device unbind: target={target_str} | pod={result.get('pod')} | method={result.get('method')} | status={result.get('http_status')}",
        )
    return 0
