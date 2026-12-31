"""Bring over a whole Bedrock server from another manager, such as Crafty.

    python import_server.py FOLDER_OR_ZIP "Name"

Takes its worlds, packs, settings, allowlist and permissions. The original is only
read, and must be stopped first: a world copied while people play can be damaged.
"""

import os
import shutil
import socket
import sys
import tempfile
import zipfile

import core_v10
import server_types


def _find(folder):
    """The folder with the server in it: this one, or one inside it."""
    for f in [folder] + sorted(e.path for e in os.scandir(folder) if e.is_dir(follow_symlinks=False)):
        if os.path.isfile(os.path.join(f, "server.properties")):
            return f
    raise ValueError("There is no server.properties in it, so this is not a server's folder")


def _links(folder, names):
    """Left out: a link can point at anything on this computer."""
    return [n for n in names if os.path.islink(os.path.join(folder, n))]


def _own_address(address):
    try:
        with socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind((address.strip("[]"), 0))
        return True
    except OSError:
        return False


def _this_address():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))     # sends nothing: it only picks the network card
            return s.getsockname()[0]
        except OSError:
            return ""


def import_server(source, name):
    """Returns (profile, notes). Raises ValueError with a reason for the person, and then leaves nothing behind."""
    name = " ".join(str(name or "").split())
    if not name:
        raise ValueError("Give the server a name")
    if not core_v10.is_workspace_configured():
        raise ValueError("Choose the folder for profiles first, in Settings > Profiles")
    room = core_v10.get_workspace()
    if zipfile.is_zipfile(source):
        with tempfile.TemporaryDirectory(dir=room) as tmp:
            with zipfile.ZipFile(source) as z:
                if sum(i.file_size for i in z.infolist()) * 2 > shutil.disk_usage(room).free:
                    raise ValueError("There is not enough free space to unpack it")
                z.extractall(tmp)
            return _import(tmp, name)
    if not os.path.isdir(source):
        raise ValueError("That is not a folder or a zip file")
    return _import(source, name)


def _import(source, name):
    source = _find(source)
    if not os.path.isdir(os.path.join(source, "worlds")):
        raise ValueError("Only Bedrock servers can be brought over this way, and this one has no worlds folder")
    profile = core_v10.make_profile_dict(core_v10.generate_profile_id(name), name, "bedrock")
    profile["runtime"]["auto_restart"] = True
    pid = profile["id"]
    folder = core_v10.create_profile_folder(profile)
    try:
        server = os.path.join(folder, "server")
        shutil.copytree(source, server, ignore=_links)
        notes, props = [], core_v10.get_v10_server_properties(pid)["props"]
        world = props.get("level-name", "").strip()
        if not os.path.isfile(os.path.join(server, "worlds", world, "level.dat")):
            raise ValueError(f"Its settings name the world '{world}', but that one is not in the worlds folder")
        ip = props.get("server-ip", "").strip()
        if ip and not _own_address(ip):
            here = _this_address()
            r = core_v10.set_v10_server_properties(pid, {"server-ip": here})
            if not r["success"]:
                raise ValueError(r["reason"])
            notes.append(f"Its own address was {ip}. That is now {here or 'empty'}, for this computer")
        core_v10.rename_profile(pid, name)
        core_v10.name_in_game(pid)
        profile = core_v10.load_profile(pid)
        if not os.path.isfile(os.path.join(server, server_types.BEDROCK_FILE)):
            notes.append("It has no server program for this system. Settings > Updates installs it")
    except (OSError, shutil.Error, ValueError) as e:
        core_v10.delete_profile_folder(pid)
        raise ValueError(str(e)) from None
    if core_v10.get_active_profile_id() is None:
        core_v10.set_active_profile_id(pid)
    return profile, notes


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    if not core_v10.is_workspace_configured():
        core_v10.set_workspace(core_v10._platform_default_workspace())
    try:
        done, said = import_server(sys.argv[1], sys.argv[2])
    except ValueError as e:
        sys.exit(str(e))
    print("\n".join([f"{done['name']} is here as {done['id']}", *said]))
