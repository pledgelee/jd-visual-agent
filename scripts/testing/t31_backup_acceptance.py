"""Restore a synthetic PostgreSQL, S3 and response-cache backup into fresh services."""

import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from botocore.exceptions import ClientError

from scripts.testing.local_services import DATABASE, LEGACY_BODY, LEGACY_KEY, s3_client, checked_run
from scripts.testing.t31_runtime_acceptance import (
    REPO, Runtime, configure, migrate, require_fixture, require_status,
)


MODULE = "scripts.testing.t31_backup_acceptance"


def digest(content):
    return sha256(content).hexdigest()


def database_archive(bundle, *, restore):
    pg_bin = Path(os.environ["JD_QA_PG_CTL"]).parent
    archive = bundle / "database.dump"
    if restore:
        command = [pg_bin / "pg_restore.exe", "--exit-on-error", "--no-owner", "--no-acl", "-d", DATABASE, archive]
    else:
        command = [pg_bin / "pg_dump.exe", "--format=custom", "--file", archive, DATABASE]
    checked_run(command, os.environ, timeout=60)


def backup(runtime, bundle):
    migrate(runtime, legacy=True)
    runtime.s3.delete_bucket(Bucket=runtime.private)
    with runtime.web("source") as (web, _), runtime.worker("source") as worker:
        pending_id, pending_request = runtime.submit(web, "sync")
        pending = runtime.wait_job(web, pending_id, "save_failed")
        assert pending["can_recover"] and not pending["assets"]
        runtime.s3.create_bucket(Bucket=runtime.private)
        complete_id, _ = runtime.submit(web, "sync")
        complete = runtime.wait_job(web, complete_id, "succeeded")
        runtime.events(("submit", "sync", worker.pid), ("submit", "sync", worker.pid))
        asset = runtime.db.asset(complete["assets"][0]["id"])

    # Take the fixture backup with both application processes stopped.
    assert runtime.keys(runtime.public) == [LEGACY_KEY]
    assert runtime.keys(runtime.private) == [asset["object_key"]]
    objects = [
        {"bucket": runtime.public, "key": LEGACY_KEY, "file": "public.object"},
        {"bucket": runtime.private, "key": asset["object_key"], "file": "private.object"},
    ]
    for item in objects:
        result = runtime.s3.get_object(Bucket=item["bucket"], Key=item["key"])
        with closing(result["Body"]) as body:
            content = body.read()
        (bundle / item["file"]).write_bytes(content)
        item.update(sha256=digest(content), content_type=result["ContentType"])
    database_archive(bundle, restore=False)
    config = Path(os.environ["JD_PROVIDER_CONFIG"])
    shutil.copyfile(config, bundle / "providers.toml")
    shutil.copytree(runtime.cache(pending_id).parent, bundle / "responses")
    manifest = {
        "objects": objects,
        "cache_sha256": digest(runtime.cache(pending_id).read_bytes()),
        "provider_config_sha256": digest(config.read_bytes()),
        "pending": pending,
        "pending_request": pending_request,
        "complete": complete,
    }
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    print(f"Backed up two buckets and cached response for {pending_id} after Web and Worker stopped", flush=True)


def restore(runtime, bundle):
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    pending, complete = manifest["pending"], manifest["complete"]
    assert not runtime.keys(runtime.public) and not runtime.keys(runtime.private)
    with runtime.db.database() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('migration_history')")
        assert cursor.fetchone() == (None,)
    database_archive(bundle, restore=True)
    runtime.db.check_schema()
    for item in manifest["objects"]:
        content = (bundle / item["file"]).read_bytes()
        assert digest(content) == item["sha256"]
        runtime.s3.put_object(Bucket=item["bucket"], Key=item["key"], Body=content, ContentType=item["content_type"])
        assert runtime.keys(item["bucket"]) == [item["key"]]
    config = Path(os.environ["JD_PROVIDER_CONFIG"])
    shutil.copyfile(bundle / "providers.toml", config)
    assert digest(config.read_bytes()) == manifest["provider_config_sha256"]
    cache = runtime.cache(pending["id"])
    shutil.copytree(bundle / "responses", cache.parent)
    assert digest(cache.read_bytes()) == manifest["cache_sha256"]

    legacy = runtime.db.job("qa-legacy-uncertain")
    assert (legacy["status"], legacy["remote_id"], legacy["usage"]) == ("uncertain", "qa-remote-uncertain", {})
    legacy_asset = runtime.db.asset("qa-legacy-asset")
    assert legacy_asset["job_id"] == "qa-legacy-success" and runtime.db.read_asset(legacy_asset) == LEGACY_BODY
    existing = complete["assets"][0]
    private = manifest["objects"][1]
    with closing(s3_client(os.environ, signed=False)) as anonymous:
        try:
            read = anonymous.get_object(Bucket=private["bucket"], Key=private["key"])
        except ClientError as error:
            assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 403
        else:
            read["Body"].close()
            raise AssertionError("Restored private object was readable anonymously")

    with runtime.web("restored") as (web, _):
        assert runtime.job(web, complete["id"]) == complete
        body = require_status(web.get(existing["url"], params={"download": "true"}), 200).content
        assert digest(body) == private["sha256"]
        require_status(web.get(existing["url"], headers={"Cookie": ""}), 401)
        assert runtime.job(web, pending["id"]) == pending
        runtime.recover(web, pending["id"])
        with runtime.worker("restored"):
            recovered = runtime.wait_job(web, pending["id"], "succeeded")
            assert (recovered["remote_id"], recovered["usage"]) == (pending["remote_id"], pending["usage"])
            [asset] = recovered["assets"]
            assert asset["id"] != existing["id"]
            assert digest(require_status(web.get(asset["url"]), 200).content) == private["sha256"]
            assert len(runtime.keys(runtime.private)) == 2 and runtime.keys(runtime.public) == [LEGACY_KEY]
            result = require_status(web.post("/api/jobs", json=manifest["pending_request"]), 202).json()
            assert result == {"created": False, "job": recovered}
            runtime.events()
    print("Restored task and asset IDs, migration history, separate buckets and response cache. Recovered with zero new provider calls.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", type=Path)
    parser.add_argument("--java", type=Path)
    parser.add_argument("--s3-jar", type=Path)
    parser.add_argument("--phase", choices=("backup", "restore"), help=argparse.SUPPRESS)
    parser.add_argument("--bundle", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.phase:
        root = require_fixture()
        configure(root)
        with closing(s3_client(os.environ)) as s3:
            phase = backup if args.phase == "backup" else restore
            phase(Runtime(root, s3), args.bundle)
        return
    if not (args.pg_bin and args.java and args.s3_jar):
        parser.error("--pg-bin, --java and --s3-jar are required")
    fixture = [
        sys.executable, "-B", REPO / "scripts/testing/local_services.py",
        "--pg-bin", args.pg_bin, "--java", args.java, "--s3-jar", args.s3_jar,
    ]
    with TemporaryDirectory(prefix="jd-t31-backup-") as bundle:
        for phase, options in (("backup", ["--legacy"]), ("restore", [])):
            subprocess.run(
                [*fixture, *options, "--", sys.executable, "-B", "-m", MODULE, "--phase", phase, "--bundle", bundle],
                cwd=REPO, check=True, timeout=240,
            )
    print("PASS backup restore", flush=True)


if __name__ == "__main__":
    main()
