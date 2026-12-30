#!/usr/bin/python3 -I
"""A stand-in for `docker` in tests/container/run.sh, where no container engine can run.

`docker compose config` is the real one (docker.real), so what a compose file and an override say together is
Compose's own answer. Images and containers are a JSON file, /tmp/engine.json, in the engine's own words. As with
the containerd image store, an image is known by its digest only while some tag points at it. Every call is
recorded in /tmp/docker-calls."""
import hashlib
import json
import os
import subprocess
import sys

REAL, WORLD, CALLS = "/usr/bin/docker.real", "/tmp/engine.json", "/tmp/docker-calls"
args = sys.argv[1:]
with open(CALLS, "a") as f:
    f.write(" ".join(args) + "\n")
if args[0] == "compose" and "config" in args:
    os.execv(REAL, [REAL, *args])
with open(WORLD) as f:
    w = json.load(f)


def end(rc=0, out=None):
    if out is not None:
        print(out if isinstance(out, str) else json.dumps(out))
    with open(WORLD, "w") as f:
        json.dump(w, f)
    sys.exit(rc)


def find(name):
    for i in w["images"]:
        if name in (i["Id"], *i["RepoTags"]) or (name in i["RepoDigests"] and i["RepoTags"]):
            return i
    return None


def tag(image, name):
    for i in w["images"]:
        i["RepoTags"] = [t for t in i["RepoTags"] if t != name]
    image["RepoTags"].append(name)


if args[0] == "compose":
    split = next(i for i, a in enumerate(args) if a in ("pull", "up"))
    base, service = args[:split], args[-1]
    config = json.loads(subprocess.run([REAL, *base, "config", "--format", "json"], check=True, capture_output=True).stdout)
    ref = config["services"][service]["image"]
    if args[split] == "pull":
        new = w["registry"][ref]
        if find(new["Id"]) is None:
            w["images"].append({**new, "RepoTags": []})
        tag(find(new["Id"]), ref)
        end()
    image = find(ref)
    if image is None:
        end(1, f"No such image: {ref}")
    files = base[2::2]
    made = subprocess.run([REAL, *base, "config", "--hash", service], check=True, capture_output=True, text=True)
    w["containers"] = [{"Id": hashlib.sha256(os.urandom(8)).hexdigest(), "Image": image["Id"], "RestartCount": 0,
                        "State": {"Status": "running", "Health": {"Status": w["health"].get(image["Id"], "healthy")}},
                        "Config": {"Env": ["PASSWORD=hunter2"], "Labels": {
                            "com.docker.compose.service": service, "com.docker.compose.config-hash": made.stdout.split()[1],
                            "com.docker.compose.project.config_files": ",".join(files),
                            "com.docker.compose.project.working_dir": os.path.dirname(files[0])}}}]
    end()
if args[0] == "ps":
    end(0, "\n".join(c["Id"] for c in w["containers"]))
if args[0] == "inspect":
    end(0, [c for c in w["containers"] if c["Id"] in args])
if args[0] == "info":
    end(0, {"DockerRootDir": "/var/lib"})
if args[0] == "logs":
    end(0, "PASSWORD=hunter2 in the log of the container")
if args[:2] == ["image", "inspect"]:
    found = find(args[2])
    end(0 if found else 1, [found] if found else [])
if args[:2] == ["image", "tag"]:
    tag(find(args[2]), args[3])
    end()
if args[:2] == ["image", "rm"] and len(args) == 3:
    found = find(args[2])
    found["RepoTags"].remove(args[2])
    if not found["RepoTags"]:
        w["images"].remove(found)
    end()
end(9)
