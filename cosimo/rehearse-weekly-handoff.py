"""Rehearse the weekly import, schedule and re-sync on a disposable restored hub.

Usage:
  python3 cosimo/rehearse-weekly-handoff.py BACKUP_DIR PUBLISHED_MANIFEST NEW_EVIDENCE_DIR

BACKUP_DIR is a hosted backup downloaded with download-backup.py. PUBLISHED_MANIFEST
is a real weekly delivery.json whose posts are already published history. The
rehearsal restores the backup into disposable PostgreSQL on an internal Docker
network with no internet route, starts one web process and no worker, and runs
cosimo/content-handoff.mjs against it through a loopback-only proxy:

1. Reimporting the published week reuses the existing records and creates nothing.
2. A rehearsal week built from the same files imports three drafts with cartoon
   and alt text, each carrying its planned Tuesday to Thursday 12:15 time.
3. A repeated import creates no duplicate.
4. A hub edit survives a later import, and a changed source never overwrites it.
5. Approved drafts are scheduled at their planned times; a rerun changes nothing.
6. A post moved or withdrawn in the hub stays as the hub left it.
7. A published post joins back to its source ID in the measurement reader.
8. The restored published history is unchanged.

Every container, volume and network is removed afterwards. No provider is called.
"""
import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parent.parent
HANDOFF = ROOT / "cosimo" / "content-handoff.mjs"
ENGINE = Path.home() / "Documents/Cosimo/cosimo-content-engine/content-engine"
IMAGE = "cosimo/brightbean:14b92fc-cosimo"
ACCOUNT = "b31e1e8c-9d30-4307-8462-968d66ba7b9c"
REHEARSAL_DATE = "2026-11-23"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def run(args, *, data=None, timeout=180, check=True):
    proc = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if check and proc.returncode:
        # Never echo stderr: it can contain runtime configuration.
        raise RuntimeError(f"Command failed: {' '.join(args[:3])} (exit {proc.returncode})")
    return proc


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main():
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    backup, published_manifest, output = (Path(p).expanduser().resolve() for p in sys.argv[1:])
    captured = json.loads((backup / "manifest.json").read_text())
    assert captured.get("status") == "captured_not_restore_verified" and captured.get("offMachine")
    for name, expected in captured["files"].items():
        assert Path(name).name == name and sha((backup / name).read_bytes()) == expected["sha256"], name
    if output.exists():
        raise ValueError("Evidence destination must be new")
    os.umask(0o077)
    output.mkdir(parents=True, mode=0o700)
    private = output / "private"
    private.mkdir(mode=0o700)
    tag = "cosimo-rehearsal-" + uuid.uuid4().hex[:10]
    net, db, web, proxy = tag + "-net", tag + "-db", tag + "-web", tag + "-proxy"
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    evidence = {"schemaVersion": 1, "startedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "backupPrefix": captured.get("capturedAt"), "appImage": IMAGE, "network": "internal, no internet route",
                "workerStarted": False, "providerCalls": 0, "checks": [], "status": "failed"}

    def shell(code):
        out = run(["docker", "exec", "-i", web, "python", "manage.py", "shell"], data=code.encode()).stdout.decode()
        return json.loads(out.strip().splitlines()[-1])

    def node(*args, ok=True):
        proc = subprocess.run(["node", str(HANDOFF), *args], capture_output=True, text=True, timeout=180, cwd=ROOT)
        if ok and proc.returncode:
            raise RuntimeError(f"content-handoff {args[0]} failed: {proc.stderr.strip()[:300]}")
        return proc

    def check(name, condition, detail=None):
        evidence["checks"].append({"check": name, "passed": bool(condition), "detail": detail})
        if not condition:
            raise AssertionError(name)

    state_code = """
import json, hashlib
from apps.composer.models import Post
from apps.publisher.models import PublishLog
rows = []
for p in Post.objects.prefetch_related('platform_posts', 'media_attachments__media_asset').order_by('created_at'):
    rows.append({'id': str(p.id), 'status': p.status, 'captionSha256': hashlib.sha256(p.caption.encode()).hexdigest(),
      'scheduledAt': p.scheduled_at.isoformat() if p.scheduled_at else None,
      'publishedAt': p.published_at.isoformat() if p.published_at else None,
      'children': [[str(c.id), c.status, c.scheduled_at.isoformat() if c.scheduled_at else None,
                    c.published_at.isoformat() if c.published_at else None, c.platform_post_id] for c in p.platform_posts.all()],
      'media': [[str(a.media_asset_id), a.alt_text or a.media_asset.alt_text] for a in p.media_attachments.all()]})
print(json.dumps({'posts': rows, 'publishLogs': PublishLog.objects.count()}))
"""
    try:
        run(["docker", "network", "create", "--internal", net])
        run(["docker", "run", "-d", "--name", db, "--network", net, "--network-alias", "db", "--restart", "no",
             "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "-e", "POSTGRES_USER=restore", "-e", "POSTGRES_DB=restore",
             captured.get("postgresImage", "postgres:18-alpine")])
        for _ in range(60):
            if run(["docker", "exec", db, "pg_isready", "-h", "127.0.0.1", "-U", "restore", "-d", "restore"], check=False).returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Disposable PostgreSQL did not become ready")
        run(["docker", "exec", "-i", db, "pg_restore", "-U", "restore", "-d", "restore", "--no-owner", "--no-acl",
             "--exit-on-error"], data=(backup / "database.dump").read_bytes(), timeout=300)
        media = private / "media-root"
        with tarfile.open(backup / "media.tar.gz", "r:gz") as archive:
            for member in archive.getmembers():
                name = Path(member.name)
                assert not name.is_absolute() and ".." not in name.parts and name.parts[0] == "media"
                target = private / "media-root" / Path(*name.parts[1:]) if len(name.parts) > 1 else media
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as source, target.open("xb") as dest:
                        shutil.copyfileobj(source, dest)
        media.mkdir(exist_ok=True)
        media.chmod(0o777)
        for path in media.rglob("*"):
            path.chmod(0o777 if path.is_dir() else 0o666)
        env = {}
        for line in (backup / "runtime.env").read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                key, value = line.split("=", 1)
                if not key.startswith(("S3_", "PLATFORM_", "GOOGLE_")):
                    env[key] = value
        env.update({"DJANGO_SETTINGS_MODULE": "config.settings.cosimo_local",
                    "DATABASE_URL": "postgres://restore@db:5432/restore", "ALLOWED_HOSTS": "localhost,127.0.0.1,web",
                    "APP_URL": f"http://localhost:{port}", "STORAGE_BACKEND": "local", "MEDIA_ROOT": "/app/media",
                    "EMAIL_SENDING_ENABLED": "false", "INTELLIGENCE_ENABLED": "false", "PORT": "8000"})
        env_file = private / "web.env"
        env_file.write_text("".join(f"{k}={v}\n" for k, v in env.items()))
        run(["docker", "run", "-d", "--name", web, "--network", net, "--network-alias", "web", "--restart", "no",
             "--env-file", str(env_file), "-v", f"{media}:/app/media", IMAGE])
        conf = private / "proxy.conf"
        conf.write_text("server { listen 8080; client_max_body_size 50m; location / { proxy_pass http://web:8000; "
                        "proxy_set_header Host 127.0.0.1; } }\n")
        conf.chmod(0o644)
        run(["docker", "create", "--name", proxy, "--restart", "no", "-p", f"127.0.0.1:{port}:8080",
             "-v", f"{conf}:/etc/nginx/conf.d/default.conf:ro", "nginx:stable-alpine"])
        run(["docker", "network", "connect", net, proxy])
        run(["docker", "start", proxy])
        for _ in range(120):
            try:
                if urllib.request.urlopen(origin + "/health/", timeout=3).status == 200:
                    break
            except Exception:
                time.sleep(1)
        else:
            raise RuntimeError("Disposable web did not become healthy")
        egress = run(["docker", "exec", web, "python", "-c",
                      "import socket; socket.create_connection(('api.linkedin.com', 443), timeout=5)"], check=False)
        check("Web process has no internet route", egress.returncode != 0)
        migrations = run(["docker", "exec", web, "python", "manage.py", "migrate", "--check"], check=False)
        check("Restored schema matches the application image", migrations.returncode == 0)

        keys = shell(f"""
import json
from apps.api_keys.services import issue_api_key
from apps.social_accounts.models import SocialAccount
account = SocialAccount.objects.get(pk='{ACCOUNT}')
from apps.members.models import WorkspaceMembership
user = WorkspaceMembership.objects.filter(workspace=account.workspace).select_related('user').first().user
a = issue_api_key(workspace=account.workspace, social_accounts=[account], issued_by=user, name='Disposable rehearsal import', permissions=['create_posts', 'upload_media'])
b = issue_api_key(workspace=account.workspace, social_accounts=[account], issued_by=user, name='Disposable rehearsal schedule', permissions=['create_posts', 'publish_directly'])
print(json.dumps({{'import': a.plaintext_token, 'schedule': b.plaintext_token}}))
""")
        import_token, schedule_token = private / "import-token", private / "schedule-token"
        import_token.write_text(keys["import"])
        schedule_token.write_text(keys["schedule"])
        journal = private / "handoff-journal.json"
        saved = json.loads((backup / "handoff-journal.json").read_text())
        saved["origin"] = origin
        journal.write_text(json.dumps(saved, indent=2))
        common = ["--url", origin, "--account", ACCOUNT, "--journal", str(journal)]
        baseline = shell(state_code)
        published_before = [p for p in baseline["posts"] if p["status"] == "published"]
        evidence["baseline"] = {"posts": len(baseline["posts"]), "published": len(published_before),
                                "publishLogs": baseline["publishLogs"]}

        # 1. Published history: reuse only.
        node("prepare", "--manifest", str(published_manifest), "--speaker", "Eliot Puplett",
             "--out", str(private / "published-bundle.json"))
        replay = json.loads(node("import", "--bundle", str(private / "published-bundle.json"), "--token-file",
                                 str(import_token), *common).stdout)
        after = shell(state_code)
        check("Published week reimport creates nothing and reports existing records",
              len(after["posts"]) == len(baseline["posts"]) and all(r["reused"] for r in replay),
              [{k: r.get(k) for k in ("sourceId", "status", "reused")} for r in replay])

        # 2. Rehearsal week from the same real files, relabeled to Monday 23 November.
        source = json.loads(published_manifest.read_text())
        week = private / "week"
        week.mkdir()
        posts = []
        for item in source["posts"]:
            text, image = week / f"pick-{item['pick']}.txt", week / f"pick-{item['pick']}.png"
            shutil.copyfile(item["text"], text)
            shutil.copyfile(item["image"], image)
            posts.append({**item, "text": str(text), "image": str(image)})
        manifest = {**source, "date": REHEARSAL_DATE, "posts": posts}
        (week / "delivery.json").write_text(json.dumps(manifest, indent=2))
        prepared = node("prepare", "--manifest", str(week / "delivery.json"), "--speaker", "Eliot Puplett",
                        "--out", str(private / "bundle.json")).stdout.strip()
        bundle = json.loads((private / "bundle.json").read_text())
        planned = [p["plannedAt"] for p in bundle["posts"]]
        check("Picks map to Tuesday, Wednesday and Thursday at 12:15 p.m. Eastern",
              planned == ["2026-11-24T17:15:00.000Z", "2026-11-25T17:15:00.000Z", "2026-11-26T17:15:00.000Z"], prepared)
        first = json.loads(node("import", "--bundle", str(private / "bundle.json"), "--token-file", str(import_token), *common).stdout)
        state1 = shell(state_code)
        by_id = {p["id"]: p for p in state1["posts"]}
        new = [by_id[r["id"]] for r in first]
        check("Import creates three drafts, unscheduled",
              len(state1["posts"]) == len(baseline["posts"]) + 3 and all(not r["reused"] and r["status"] == "draft" for r in first)
              and all(p["status"] == "draft" and p["scheduledAt"] is None for p in new))
        check("Each draft carries its cartoon with the cartoon's alt text",
              all(len(p["media"]) == 1 and p["media"][0][1] == b["altText"] and b["altText"] for p, b in zip(new, bundle["posts"])),
              [p["media"][0][1][:80] for p in new])
        check("Each draft caption matches the delivered text exactly",
              all(p["captionSha256"] == b["textSha256"] for p, b in zip(new, bundle["posts"])))

        # 3. Replay creates no duplicate.
        second = json.loads(node("import", "--bundle", str(private / "bundle.json"), "--token-file", str(import_token), *common).stdout)
        check("Repeated import reuses all three drafts",
              len(shell(state_code)["posts"]) == len(state1["posts"]) and [r["id"] for r in second] == [r["id"] for r in first]
              and all(r["reused"] for r in second))

        # 4. A hub edit survives; a changed source never overwrites it.
        def api(method, route, token, body=None):
            request = urllib.request.Request(origin + "/api/v1/" + route, method=method,
                                             data=json.dumps(body).encode() if body is not None else None,
                                             headers={"Authorization": "Bearer " + token.read_text().strip(),
                                                      "Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read())
        edited_caption = bundle["posts"][0]["caption"].rstrip("\n") + "\n\nEdited in the hub during the rehearsal."
        api("PATCH", f"posts/{first[0]['id']}", import_token, {"caption": edited_caption})
        changed = json.loads((private / "bundle.json").read_text())
        changed["posts"][1]["caption"] += "Changed source after import.\n"
        changed["posts"][1]["textSha256"] = sha(changed["posts"][1]["caption"].encode())
        (private / "changed-bundle.json").write_text(json.dumps(changed))
        resync = json.loads(node("import", "--bundle", str(private / "changed-bundle.json"), "--token-file", str(import_token), *common).stdout)
        state2 = {p["id"]: p for p in shell(state_code)["posts"]}
        check("A later import keeps the hub edit and refuses to overwrite a changed source",
              state2[first[0]["id"]]["captionSha256"] == sha(edited_caption.encode())
              and resync[1]["status"] == "source_changed" and state2[first[1]["id"]]["captionSha256"] == bundle["posts"][1]["textSha256"]
              and len(state2) == len(state1["posts"]), [r["status"] for r in resync])

        # 5. Monday approval, then schedule.
        approval = private / "approval.json"
        approval.write_text(json.dumps({"date": REHEARSAL_DATE, "approvedBy": "Rehearsal only, not Eliot",
                                        "approvedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                        "evidence": "Disposable rehearsal record", "sourceIds": [p["sourceId"] for p in bundle["posts"]]}))
        refused = node("schedule", "--bundle", str(private / "bundle.json"), "--approval", str(approval),
                       "--token-file", str(import_token), *common, ok=False)
        state_refused = {p["id"]: p for p in shell(state_code)["posts"]}
        journal_data = json.loads(journal.read_text())
        check("The draft-only import key cannot schedule, and the refusal leaves no schedule marker",
              refused.returncode != 0 and all(state_refused[r["id"]]["status"] == "draft" for r in first)
              and not any("scheduleRequestedAt" in journal_data["posts"][p["sourceId"]] for p in bundle["posts"]))
        scheduled = json.loads(node("schedule", "--bundle", str(private / "bundle.json"), "--approval", str(approval),
                                    "--token-file", str(schedule_token), *common).stdout)
        state3 = {p["id"]: p for p in shell(state_code)["posts"]}
        times = [state3[r["id"]]["scheduledAt"] for r in first]
        check("Approved drafts are scheduled at their planned 12:15 times",
              all(r["status"] == "scheduled" for r in scheduled)
              and [datetime.datetime.fromisoformat(t).astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M") for t in times]
              == ["2026-11-24T17:15", "2026-11-25T17:15", "2026-11-26T17:15"]
              and all(c[1] == "scheduled" for r in first for c in state3[r["id"]]["children"]), times)
        check("Scheduling kept the hub edit and every image",
              state3[first[0]["id"]]["captionSha256"] == sha(edited_caption.encode())
              and all(state3[r["id"]]["media"] == by_id[r["id"]]["media"] for r in first))
        rerun = json.loads(node("schedule", "--bundle", str(private / "bundle.json"), "--approval", str(approval),
                                "--token-file", str(schedule_token), *common).stdout)
        check("A repeated schedule run changes nothing", [r["status"] for r in rerun] == ["scheduled"] * 3
              and {p["id"]: p for p in shell(state_code)["posts"]} == state3)

        # 6. Hub moves and withdrawals stand.
        moved_to = "2026-11-27T17:15:00+00:00"
        api("PATCH", f"posts/{first[1]['id']}", schedule_token, {"scheduled_at": moved_to})
        api("POST", f"posts/{first[2]['id']}/cancel", schedule_token, {})
        state4 = {p["id"]: p for p in shell(state_code)["posts"]}
        after_hub = json.loads(node("schedule", "--bundle", str(private / "bundle.json"), "--approval", str(approval),
                                    "--token-file", str(schedule_token), *common).stdout)
        state5 = {p["id"]: p for p in shell(state_code)["posts"]}
        check("A post moved or withdrawn in the hub stays as the hub left it",
              [r["status"] for r in after_hub] == ["scheduled", "rescheduled_in_hub", "withdrawn_in_hub"] and state5 == state4,
              [r["status"] for r in after_hub])

        # 7. Measurement join after publication (state set in the disposable database only).
        shell(f"""
import json
from django.utils import timezone
from apps.composer.models import Post
p = Post.objects.get(pk='{first[0]['id']}')
for c in p.platform_posts.all():
    c.status = 'published'; c.published_at = timezone.now(); c.platform_post_id = 'urn:li:share:1000000000000000001'
    c.save(update_fields=['status', 'published_at', 'platform_post_id'])
p.published_at = timezone.now(); p.save(update_fields=['published_at'])
print(json.dumps({{'ok': True}}))
""")
        observe = subprocess.run(["node", "-e", f"""
require({json.dumps(str(ENGINE / 'lib/publisher-observations.cjs'))}).collectPublisherObservations({{
  journalFile: {json.dumps(str(journal))}, tokenFile: {json.dumps(str(import_token))}, receiptDir: {json.dumps(str(private / 'no-receipts'))}
}}).then(r => console.log(JSON.stringify(r.posts.map(p => ({{source_id: p.source_id, identity_match: p.identity_match,
  caption_match: p.caption_match, status: p.status, publications: p.publications.map(x => ({{published: x.published, url: x.published_url}}))}})))))
"""], capture_output=True, text=True, timeout=120)
        joined = {p["source_id"]: p for p in json.loads(observe.stdout)}
        pick1 = joined.get(bundle["posts"][0]["sourceId"], {})
        check("A published post joins back to its source ID for measurement",
              pick1.get("identity_match") is True and pick1.get("status") == "published"
              and pick1["publications"][0]["url"] == "https://www.linkedin.com/feed/update/urn:li:share:1000000000000000001/"
              and pick1.get("caption_match") == "different",
              {"pick1": pick1, "sourceIdsJoined": sorted(k for k, v in joined.items() if v["identity_match"])})

        # 8. History unchanged.
        final = {p["id"]: p for p in shell(state_code)["posts"]}
        check("Restored published history is unchanged",
              all(final[p["id"]] == p for p in published_before) and shell(state_code)["publishLogs"] == baseline["publishLogs"])
        evidence["results"] = {"import": first, "reimport": second, "resync": resync, "schedule": scheduled,
                               "rerun": rerun, "afterHubChanges": after_hub}
    except BaseException as exc:
        evidence["failureType"] = type(exc).__name__
        evidence["failure"] = str(exc)[:500]
    finally:
        if evidence.get("failureType"):
            # Private diagnostics only; the evidence file never includes them.
            for container in [web, proxy]:
                logs = subprocess.run(["docker", "logs", "--tail", "80", container], capture_output=True, timeout=30)
                (private / f"{container.rsplit('-', 1)[-1]}.log").write_bytes(logs.stdout + logs.stderr)
        for container in [proxy, web, db]:
            subprocess.run(["docker", "rm", "-f", "-v", container], capture_output=True, timeout=60)
        subprocess.run(["docker", "network", "rm", net], capture_output=True, timeout=60)
        left = run(["docker", "ps", "-a", "--filter", "name=" + tag, "--format", "{{.Names}}"]).stdout.strip()
        nets = run(["docker", "network", "ls", "--filter", "name=" + tag, "--format", "{{.Name}}"]).stdout.strip()
        evidence["disposableResourcesRemoved"] = not left and not nets
        shutil.rmtree(private / "media-root", ignore_errors=True)
        for name in ("import-token", "schedule-token", "web.env"):
            (private / name).unlink(missing_ok=True)
        passed = evidence["disposableResourcesRemoved"] and "failureType" not in evidence and all(c["passed"] for c in evidence["checks"])
        evidence["status"] = "passed" if passed else "failed"
        evidence["completedAt"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        (output / "verification.json").write_text(json.dumps(evidence, indent=2) + "\n")
    print(json.dumps({"status": evidence["status"], "checks": [c["check"] for c in evidence["checks"]],
                      "evidence": str(output / "verification.json"), "failure": evidence.get("failure")}, indent=2))
    if evidence["status"] != "passed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
