"""CTFd client — async httpx, token + session auth."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (Windows NT 6.1; WOW64) AppleWebKit/537.36"


@dataclass
class SubmitResult:
    status: str  # "correct" | "already_solved" | "incorrect" | "ratelimited" | "paused" | "forbidden" | "unknown"
    message: str
    display: str


@dataclass
class CTFdClient:
    base_url: str = "http://localhost:8000"
    token: str = ""
    username: str = "admin"
    password: str = "admin"
    local_mode: bool = False
    challenges_root: str = "challenges"

    _client: httpx.AsyncClient | None = field(default=None, repr=False)
    _csrf_token: str = ""
    _logged_in: bool = False
    _challenge_ids: dict[str, int] = field(default_factory=dict)

    def _slugify(self, name: str) -> str:
        slug = re.sub(r'[<>:"/\\|?*.\x00-\x1f]', "", name.lower().strip())
        slug = re.sub(r"[\s_]+", "-", slug)
        return re.sub(r"-+", "-", slug).strip("-") or "challenge"

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self.local_mode:
            return None  # type: ignore
        if self._client is None:
            # verify=False: CTFd instances often use self-signed certs or HTTP.
            # This is a CTF tool, not production infrastructure.
            self._client = httpx.AsyncClient(
                base_url=self.base_url.rstrip("/"),
                follow_redirects=False,
                verify=False,
                timeout=30.0,
                headers={"User-Agent": USER_AGENT},
            )
        return self._client

    async def _ensure_logged_in(self) -> None:
        if self.local_mode:
            return
        if self._logged_in or self.token:
            return
        client = await self._ensure_client()

        # GET login page for nonce
        resp = await client.get("/login")
        m = re.search(r'id="nonce"[^>]*value="([^"]+)"', resp.text)
        if not m:
            m = re.search(r'name="nonce"[^>]*value="([^"]+)"', resp.text)
        if not m:
            raise RuntimeError("Could not find nonce on CTFd login page")
        nonce = m.group(1)

        # POST credentials
        resp = await client.post(
            "/login",
            data={
                "name": self.username,
                "password": self.password,
                "_submit": "Submit",
                "nonce": nonce,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if resp.status_code == 200:
            raise RuntimeError("CTFd login failed — bad credentials")
        self._logged_in = True

    async def _get_csrf(self) -> str:
        if self.local_mode:
            return ""
        if self._csrf_token:
            return self._csrf_token
        client = await self._ensure_client()
        resp = await client.get("/challenges")
        m = re.search(r"csrfNonce':\s*\"([A-Fa-f0-9]+)\"", resp.text)
        if not m:
            raise RuntimeError("Could not find csrfNonce on CTFd challenges page")
        self._csrf_token = m.group(1)
        return self._csrf_token

    def _base_headers(self) -> dict[str, str]:
        h: dict[str, str] = {"Content-Type": "application/json"}
        if self.token:
            h["Authorization"] = f"Token {self.token}"
        return h

    async def _get(self, path: str) -> Any:
        if self.local_mode:
            return {}
        await self._ensure_logged_in()
        client = await self._ensure_client()
        resp = await client.get(f"/api/v1{path}", headers=self._base_headers())
        resp.raise_for_status()
        return resp.json()

    async def _post(self, path: str, body: dict[str, Any]) -> Any:
        if self.local_mode:
            return {}
        await self._ensure_logged_in()
        client = await self._ensure_client()
        headers = self._base_headers()
        if not self.token:
            headers["CSRF-Token"] = await self._get_csrf()
        resp = await client.post(
            f"/api/v1{path}",
            json=body,
            headers=headers,
        )
        # Retry once on 403 — CSRF token may have gone stale
        if resp.status_code == 403 and not self.token:
            self._csrf_token = ""
            headers["CSRF-Token"] = await self._get_csrf()
            resp = await client.post(
                f"/api/v1{path}",
                json=body,
                headers=headers,
            )
        resp.raise_for_status()
        return resp.json()

    async def fetch_challenge_stubs(self) -> list[dict[str, Any]]:
        """Fetch lightweight challenge list (no per-challenge detail fetch)."""
        if self.local_mode:
            from pathlib import Path
            import yaml
            stubs = []
            root = Path(self.challenges_root)
            if not root.exists():
                return []
            idx = 1
            for d in sorted(root.iterdir()):
                if d.is_dir():
                    meta_path = d / "metadata.yml"
                    if meta_path.exists():
                        try:
                            with open(meta_path, encoding="utf-8") as f:
                                meta = yaml.safe_load(f) or {}
                            name = meta.get("name", d.name)
                            stubs.append({
                                "id": meta.get("id", idx),
                                "name": name,
                                "category": meta.get("category", ""),
                                "value": meta.get("value", 0),
                                "type": "standard",
                            })
                            idx += 1
                        except Exception as e:
                            logger.warning(f"Failed to read metadata for stub in {d}: {e}")
            return stubs

        data = await self._get("/challenges?per_page=500")
        return [ch for ch in data.get("data", []) if ch.get("type") != "hidden"]

    async def get_challenge_id(self, name: str) -> int:
        if name in self._challenge_ids:
            return self._challenge_ids[name]

        if self.local_mode:
            stubs = await self.fetch_challenge_stubs()
            for stub in stubs:
                self._challenge_ids[stub["name"]] = stub["id"]
            if name not in self._challenge_ids:
                self._challenge_ids[name] = len(self._challenge_ids) + 1
            return self._challenge_ids[name]

        data = await self._get("/challenges?per_page=500")
        for ch in data.get("data", []):
            self._challenge_ids[ch["name"]] = ch["id"]

        if name not in self._challenge_ids:
            raise RuntimeError(f'Challenge "{name}" not found in CTFd')
        return self._challenge_ids[name]

    async def submit_flag(self, challenge_name: str, flag: str) -> SubmitResult:
        if self.local_mode:
            from pathlib import Path
            import yaml
            root = Path(self.challenges_root)
            target_dir = None
            slug = self._slugify(challenge_name)
            
            if (root / slug).exists():
                target_dir = root / slug
            else:
                for d in root.iterdir():
                    if d.is_dir():
                        meta_path = d / "metadata.yml"
                        if meta_path.exists():
                            try:
                                with open(meta_path, encoding="utf-8") as f:
                                    meta = yaml.safe_load(f) or {}
                                if meta.get("name") == challenge_name:
                                    target_dir = d
                                    break
                            except Exception:
                                pass
            
            if not target_dir:
                target_dir = root / slug
                target_dir.mkdir(parents=True, exist_ok=True)
                
            flag_file = target_dir / "flag.txt"
            flag_file.write_text(flag.strip(), encoding="utf-8")
            logger.info(f"[Local Mode] Saved flag to {flag_file.resolve()}")
            
            return SubmitResult(
                status="correct",
                message="Flag saved to local file",
                display=f'CORRECT (Local Mode) — flag "{flag}" saved to {flag_file.name}.'
            )

        challenge_id = await self.get_challenge_id(challenge_name)
        try:
            resp = await self._post(
                "/challenges/attempt",
                {"challenge_id": challenge_id, "submission": flag},
            )
        except httpx.HTTPStatusError as e:
            # CTFd answers 429 when too many wrong attempts were made recently,
            # and 403 while the CTF is paused / not started / already over.
            code = e.response.status_code
            try:
                body = e.response.json()
                message = (body.get("data") or {}).get("message") or str(body.get("errors") or "")
            except Exception:
                message = e.response.text[:200]
            status = {429: "ratelimited", 403: "forbidden"}.get(code, f"http_{code}")
            return SubmitResult(status, message, f"{status.upper()} — {message}".strip())
        status = resp.get("data", {}).get("status", "unknown")
        message = resp.get("data", {}).get("message", "")

        if status == "correct":
            return SubmitResult("correct", message, f'CORRECT — "{flag}" accepted. {message}'.strip())
        if status == "already_solved":
            return SubmitResult(
                "already_solved", message, f'ALREADY SOLVED — "{flag}" accepted. {message}'.strip()
            )
        if status == "incorrect":
            return SubmitResult(
                "incorrect", message, f'INCORRECT — "{flag}" rejected. {message}'.strip()
            )
        if status in ("ratelimited", "paused"):
            return SubmitResult(status, message, f"{status.upper()} — {message}".strip())
        return SubmitResult("unknown", message, f"Unknown status: {status}")

    async def fetch_challenge(self, name: str) -> dict[str, Any] | None:
        """Fetch one challenge's detail by name (2 requests instead of N+1)."""
        if self.local_mode:
            return next((c for c in await self.fetch_all_challenges() if c.get("name") == name), None)
        data = await self._get("/challenges?per_page=500")
        stub = next(
            (c for c in data.get("data", []) if c.get("name") == name and c.get("type") != "hidden"),
            None,
        )
        if not stub:
            return None
        self._challenge_ids[stub["name"]] = stub["id"]
        detail = await self._get(f"/challenges/{stub['id']}")
        return detail.get("data")

    async def fetch_all_challenges(self) -> list[dict[str, Any]]:
        if self.local_mode:
            from pathlib import Path
            import yaml
            challenges = []
            root = Path(self.challenges_root)
            if not root.exists():
                return []
            idx = 1
            for d in sorted(root.iterdir()):
                if d.is_dir():
                    meta_path = d / "metadata.yml"
                    if meta_path.exists():
                        try:
                            with open(meta_path, encoding="utf-8") as f:
                                meta = yaml.safe_load(f) or {}
                            challenges.append({
                                "id": meta.get("id", idx),
                                "name": meta.get("name", d.name),
                                "category": meta.get("category", ""),
                                "description": meta.get("description", ""),
                                "value": meta.get("value", 0),
                                "connection_info": meta.get("connection_info", ""),
                                "tags": meta.get("tags", []),
                                "solves": meta.get("solves", 0),
                                "hints": meta.get("hints", []),
                                "files": [],
                            })
                            idx += 1
                        except Exception as e:
                            logger.warning(f"Failed to read metadata for challenge in {d}: {e}")
            return challenges

        data = await self._get("/challenges?per_page=500")
        challenges = []
        for stub in data.get("data", []):
            if stub.get("type") == "hidden":
                continue
            detail = await self._get(f"/challenges/{stub['id']}")
            challenges.append(detail["data"])
        return challenges

    async def auth_scope(self) -> dict:
        """Describe whose solves count as 'solved' — team-wide vs individual.

        fetch_solved_names() skips challenges solved by the team only when the
        account has a team_id. If it doesn't (individual account), a teammate's
        solve is invisible here, so this lets startup warn loudly instead of
        silently scoping to the user's own solves.
        """
        if self.local_mode:
            return {"mode": "local", "detail": "local mode (no CTFd solve detection)"}
        try:
            me = await self._get("/users/me")
            d = me.get("data", {}) or {}
            team_id = d.get("team_id")
            if team_id:
                return {"mode": "team", "team_id": team_id, "name": d.get("name"),
                        "detail": f"team-wide (team_id={team_id})"}
            return {"mode": "user", "user_id": d.get("id"), "name": d.get("name"),
                    "detail": "INDIVIDUAL account — teammates' solves are NOT detected"}
        except Exception as e:
            return {"mode": "unknown", "detail": f"could not determine scope ({e})"}

    async def fetch_solved_names(self) -> set[str]:
        if self.local_mode:
            from pathlib import Path
            solved = set()
            root = Path(self.challenges_root)
            if not root.exists():
                return solved
            for d in root.iterdir():
                if d.is_dir():
                    if (d / "flag.txt").exists():
                        meta_path = d / "metadata.yml"
                        name = None
                        if meta_path.exists():
                            try:
                                import yaml
                                with open(meta_path, encoding="utf-8") as f:
                                    meta = yaml.safe_load(f) or {}
                                name = meta.get("name")
                            except Exception:
                                pass
                        if not name:
                            name = d.name
                        solved.add(name)
            return solved

        try:
            me = await self._get("/users/me")
            user_data = me.get("data", {})
            # Use team solves if on a team, otherwise user solves
            team_id = user_data.get("team_id")
            if team_id:
                # /teams/me works even when the CTFd hides /teams/{id} (404)
                solves = await self._get("/teams/me/solves")
            else:
                user_id = user_data.get("id")
                if not user_id:
                    return set()
                solves = await self._get(f"/users/{user_id}/solves")
            return {
                s["challenge"]["name"]
                for s in solves.get("data", [])
                if s.get("challenge", {}).get("name")
            }
        except Exception:
            logger.warning("Could not fetch solved challenges", exc_info=True)
            return set()

    async def pull_challenge(self, challenge: dict[str, Any], output_dir: str) -> str:
        """Download a challenge's distfiles and write metadata.yml.

        Returns the challenge directory path.
        """
        if self.local_mode:
            from pathlib import Path
            name = challenge.get("name", f"challenge-{challenge['id']}")
            slug = self._slugify(name)
            ch_dir = Path(output_dir) / slug
            ch_dir.mkdir(parents=True, exist_ok=True)
            return str(ch_dir)

        from pathlib import Path
        from urllib.parse import urlparse

        import yaml

        name = challenge.get("name", f"challenge-{challenge['id']}")
        # Slugify
        slug = re.sub(r'[<>:"/\\|?*.\x00-\x1f]', "", name.lower().strip())
        slug = re.sub(r"[\s_]+", "-", slug)
        slug = re.sub(r"-+", "-", slug).strip("-") or "challenge"

        ch_dir = Path(output_dir) / slug
        ch_dir.mkdir(parents=True, exist_ok=True)

        # Download distfiles using the logged-in session
        await self._ensure_logged_in()
        client = await self._ensure_client()
        for raw_url in challenge.get("files") or []:
            dist_dir = ch_dir / "distfiles"
            dist_dir.mkdir(exist_ok=True)
            url = raw_url if raw_url.startswith("http") else f"{self.base_url.rstrip('/')}/{raw_url.lstrip('/')}"
            url_path = urlparse(url).path
            fname = url_path.rstrip("/").rsplit("/", 1)[-1] or "file"
            dest = dist_dir / fname
            if not dest.exists():
                try:
                    # Only send auth headers to our CTFd server
                    headers = self._base_headers() if urlparse(url).hostname == urlparse(self.base_url).hostname else {}
                    resp = await client.get(
                        url, headers=headers,
                        follow_redirects=True, timeout=60.0,
                    )
                    resp.raise_for_status()
                    dest.write_bytes(resp.content)
                    logger.info(f"Downloaded: {fname} ({len(resp.content)} bytes)")
                except Exception as e:
                    logger.warning(f"Failed to download {url}: {e}")

        # Write metadata.yml
        from markdownify import markdownify as html2md

        desc = challenge.get("description") or ""
        try:
            desc = html2md(desc, heading_style="atx", escape_asterisks=False)
        except Exception:
            pass

        tags = [t["value"] if isinstance(t, dict) else str(t) for t in (challenge.get("tags") or [])]
        meta = {
            "name": name,
            "category": challenge.get("category", ""),
            "description": desc.strip(),
            "value": challenge.get("value", 0),
            "connection_info": challenge.get("connection_info") or "",
            "tags": tags,
            "solves": challenge.get("solves", 0),
        }
        # Add hints
        hints = []
        for h in challenge.get("hints") or []:
            hint = {"cost": h.get("cost", 0)}
            if h.get("content"):
                hint["content"] = h["content"]
            hints.append(hint)
        if hints:
            meta["hints"] = hints

        (ch_dir / "metadata.yml").write_text(
            yaml.dump(meta, allow_unicode=True, default_flow_style=False, sort_keys=False)
        )

        return str(ch_dir)

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()
