"""Mirror the ZIP of a published NAG Consumables release to CurseForge (project 1859591), byte for byte.

Adapted from NAGJourney-pub's scripts/upload_curseforge.py. Run by .github/workflows/curseforge-release.yml.
Environment: RELEASE_TAG (vX.Y.Z or vX.Y.Z-betaN), DRY_RUN ("true": everything but the upload), CF_API_TOKEN (the
repository secret; never printed), CURSEFORGE_PROJECT_ID, GITHUB_REPOSITORY, GITHUB_SHA, GH_TOKEN (for gh).
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

PRODUCT = "NAG_Consumables"
TOC = "NAG_Consumables/NAG_Consumables_camelot.toc"
CURSEFORGE = "https://wow.curseforge.com/api"
TAG = re.compile(r"v(\d+\.\d+\.\d+)(-beta\d+)?")
SECRET = "CF_API_TOKEN"


def read_release(repository, tag):
    release = json.loads(subprocess.check_output(
        ["gh", "api", f"repos/{repository}/releases/tags/{tag}"], text=True, encoding="utf-8"))
    if release["tag_name"] != tag or release["draft"] or not release["published_at"]:
        raise ValueError("A published GitHub release is required.")
    return release


def verify_package(directory, version):
    """The release's own ZIP, checked against SHA256SUMS and the manifest; returns (zip path, game version name)."""
    filename = f"{PRODUCT}-{version}.zip"
    package = directory / filename
    manifest = json.loads((directory / f"{PRODUCT}-{version}-manifest.json").read_text(encoding="utf-8"))
    client = manifest["supportedClient"]
    interface = client["interface"]
    if (manifest["product"] != PRODUCT or manifest["version"] != version or client["folder"] != "_forever_"
            or type(interface) is not int or not 16000 <= interface <= 16099):
        raise ValueError("Release manifest does not describe a supported Forever package.")
    with package.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    sums = [line.split() for line in (directory / "SHA256SUMS").read_text(encoding="ascii").splitlines() if line]
    info = manifest["package"]
    if ([digest, filename] not in sums or info["filename"] != filename or info["sha256"] != digest
            or info["size"] != package.stat().st_size):
        raise ValueError("Release ZIP, manifest and SHA256SUMS do not match.")
    with zipfile.ZipFile(package) as archive:
        files = archive.namelist()
        folders = {name.split("/", 1)[0] for name in files}
        if (len(files) != len(set(files)) or len(files) != info["fileCount"] or folders != {PRODUCT}
                or any("\\" in name or ".." in name.split("/") for name in files) or archive.testzip() is not None):
            raise ValueError("Release ZIP has invalid contents.")
        toc = archive.read(TOC).decode("utf-8-sig").splitlines()
        for key, value in (("Interface", str(interface)), ("Version", version)):
            header = f"## {key}:"
            if [line for line in toc if line.startswith(header)] != [f"{header} {value}"]:
                raise ValueError(f"{TOC} has unexpected {key} metadata.")
    game_version = f"{interface // 10000}.{interface // 100 % 100}.{interface % 100}"
    print(f"Verified {filename} ({digest}) for WoW {game_version}.", flush=True)
    return package, game_version


class RequestFailed(ValueError):
    """A CurseForge request that failed: `status` the HTTP code (None when none came back), `curl` curl's exit code."""

    def __init__(self, message, status, curl):
        super().__init__(message)
        self.status, self.curl = status, curl

    def never_arrived(self):
        """True when the request surely did not create a file: curl could not resolve or connect (6, 7), or
        CurseForge refused it (4xx). A timeout, a 5xx or a broken answer may hide an upload that happened."""
        return self.curl in (6, 7) or (self.status is not None and 400 <= self.status < 500)


def curseforge_request(path, token, directory, *arguments):
    response = directory / "curseforge-response.json"
    response.unlink(missing_ok=True)  # curl leaves the file as it was when no answer comes: never show an old one
    # The token goes through stdin as a header file: never in the URL, the command line or the log.
    result = subprocess.run([
        "curl", "-q", "--silent", "--show-error", "--max-time", "120", "--proto", "=https", "--header", "@-",
        "--output", str(response), "--write-out", "%{http_code}", *arguments, f"{CURSEFORGE}{path}",
    ], input=f"X-Api-Token: {token}\n", text=True, capture_output=True)
    if result.returncode or not re.fullmatch(r"2\d\d", result.stdout):
        status = int(result.stdout) if re.fullmatch(r"\d{3}", result.stdout) else None
        reason = ""
        if response.exists():  # CurseForge's own answer (it never holds the token), cut short and on one line
            reason = " ".join(response.read_text(encoding="utf-8", errors="replace").split())[:300]
        raise RequestFailed(f"CurseForge request {path} failed (HTTP {status or 'unavailable'}, curl exit "
                            f"{result.returncode}){': ' + reason if reason else ''}.", status, result.returncode)
    try:
        return json.loads(response.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ValueError(f"CurseForge answered {path} with something that is not JSON ({error}).")


def resolve_version(versions, name):
    """The one CurseForge game version id whose name is `name` (e.g. 1.60.1)."""
    if not (isinstance(versions, list) and all(isinstance(entry, dict) for entry in versions)):
        raise ValueError("CurseForge's game version list is not a list of versions.")
    matches = [entry.get("id") for entry in versions if entry.get("name") == name]
    if len(matches) != 1 or type(matches[0]) is not int or matches[0] <= 0:
        raise ValueError(f"CurseForge must list exactly one game version named {name} (found {len(matches)}).")
    return matches[0]


def metadata(release, version, beta, version_id):
    return {
        "changelog": release.get("body") or f"NAG Consumables {version}",
        "changelogType": "markdown",
        "displayName": f"NAG Consumables {version}",
        "gameVersions": [version_id],
        "releaseType": "beta" if beta else "release",
    }


def reserved(repository, tag):
    """True when the tag's upload reservation already exists (uploaded, or attempted with an unknown outcome)."""
    return subprocess.run(["gh", "api", f"repos/{repository}/git/ref/tags/curseforge-upload/{tag}"],
                          capture_output=True).returncode == 0


def release_reservation(repository, tag):
    """Drop the reservation of an upload that surely never arrived, so a re-run may try again."""
    result = subprocess.run(["gh", "api", "--method", "DELETE",
                             f"repos/{repository}/git/refs/tags/curseforge-upload/{tag}"], capture_output=True)
    return result.returncode == 0


def reserve_upload(repository, tag):
    # The upload API has no idempotency key: one upload per tag, across event redeliveries and manual runs.
    reference = f"refs/tags/curseforge-upload/{tag}"
    result = subprocess.run(["gh", "api", "--method", "POST", f"repos/{repository}/git/refs",
                             "-f", f"ref={reference}", "-f", f"sha={os.environ['GITHUB_SHA']}"], capture_output=True)
    if result.returncode:
        raise ValueError(f"Could not reserve {reference}: it exists (already uploaded or attempted) or the token may not "
                         "write refs. Check CurseForge and the earlier runs before deleting it to retry.")


def main():
    tag = os.environ.get("RELEASE_TAG", "")
    match = TAG.fullmatch(tag)
    if not match:
        raise ValueError("Use a stable vX.Y.Z or beta vX.Y.Z-betaN release tag.")
    version, beta = tag[1:], bool(match[2])
    dry_run = os.environ.get("DRY_RUN", "false") == "true"
    repository = os.environ["GITHUB_REPOSITORY"]
    project = os.environ.get("CURSEFORGE_PROJECT_ID", "")
    token = os.environ.get(SECRET, "")
    if not re.fullmatch(r"[1-9]\d*", project):
        raise ValueError("CURSEFORGE_PROJECT_ID is not a project id.")
    if any(c in token for c in "\r\n"):
        raise ValueError(f"The {SECRET} secret holds a line break.")
    if not token and not dry_run:
        raise ValueError(f"The {SECRET} repository secret is not set: nothing was uploaded. Set it (Settings -> "
                         "Secrets and variables -> Actions) and re-run this workflow for the tag.")
    release = read_release(repository, tag)
    if release["prerelease"] != beta:
        raise ValueError("The release's prerelease flag must match its tag.")
    with tempfile.TemporaryDirectory(prefix="nagc-release-") as directory:
        directory = Path(directory)
        subprocess.run(["gh", "release", "download", tag, "--repo", repository, "--dir", str(directory),
                        "--pattern", f"{PRODUCT}-{version}.zip", "--pattern", f"{PRODUCT}-{version}-manifest.json",
                        "--pattern", "SHA256SUMS"], check=True)
        package, game_version = verify_package(directory, version)
        if token:
            version_id = resolve_version(curseforge_request("/game/versions", token, directory), game_version)
        else:
            version_id = f"<the id CurseForge lists for {game_version}: needs {SECRET}>"
        payload = metadata(release, version, beta, version_id)
        print(f"CurseForge project {project}, game version {game_version} ({version_id}).", flush=True)
        if dry_run:
            print("DRY RUN, nothing uploaded. The upload would POST "
                  f"{CURSEFORGE}/projects/{project}/upload-file with file={package.name} and metadata:")
            print(json.dumps(payload, indent=2))
            if not token:
                print(f"::warning::{SECRET} is not set: a real run would fail before uploading.")
            if reserved(repository, tag):
                print(f"::warning::{tag} is already reserved (curseforge-upload/{tag}): a real run would stop there.")
            return
        meta = directory / "metadata.json"
        meta.write_text(json.dumps(payload), encoding="utf-8")
        reserve_upload(repository, tag)
        try:
            result = curseforge_request(f"/projects/{project}/upload-file", token, directory,
                                        "--form", f"metadata=<{meta}", "--form", f"file=@{package}")
        except RequestFailed as error:
            if error.never_arrived() and release_reservation(repository, tag):
                raise ValueError(f"{error} Nothing was uploaded; the reservation is released, so a re-run may retry.")
            raise ValueError(f"{error} The outcome is unknown: curseforge-upload/{tag} stays. Check the project's "
                             "files on CurseForge before deleting it to retry.")
        file_id = result.get("id") if isinstance(result, dict) else None
        if type(file_id) is not int or file_id <= 0:
            raise ValueError("CurseForge returned no file id. Check the project before retrying.")
        print(f"CurseForge accepted {tag} as file {file_id} (it is reviewed before it goes public).")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError, zipfile.BadZipFile) as error:
        sys.exit(f"::error::{error}")
