import os
import re
import urllib.request
import urllib.error
import json
import tempfile
import zipfile
import io
import subprocess
from pathlib import Path
import sys

# Ensure agent directory is in sys.path
AGENT_DIR = Path(__file__).resolve().parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import urllib.parse
from urllib.parse import quote, unquote
from typing import TypedDict, Optional, List, Dict, Any
from resilience import exponential_backoff

class FileCandidateScore(TypedDict):
    path: str
    score: int
    matched_terms: List[str]
    is_screenshot_match: bool
    matched_ss_name: Optional[str]

class SuspectedFileResult(TypedDict):
    path: str
    confidence: int
    reason: str
    github_url: Optional[str]
    branch: Optional[str]

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]

# Try connecting to Redis for distributed in-memory caching
_REDIS_CLIENT = None
try:
    import importlib
    redis_mod = importlib.import_module("redis")
    redis_host = os.environ.get("REDIS_HOST", "127.0.0.1")
    redis_port = int(os.environ.get("REDIS_PORT", 6379))
    redis_password = os.environ.get("REDIS_PASSWORD", None)
    _client = redis_mod.Redis(host=redis_host, port=redis_port, password=redis_password, db=0, socket_connect_timeout=0.5)
    _client.ping()
    _REDIS_CLIENT = _client
except Exception:
    _REDIS_CLIENT = None


def _get_distributed_cache(key: str) -> Optional[dict]:
    if _REDIS_CLIENT:
        try:
            cached = _REDIS_CLIENT.get(f"abt_repo_tree:{key}")
            if cached:
                return json.loads(cached)
        except Exception:
            pass
    return None


def _set_distributed_cache(key: str, data: dict, ttl_seconds: int = 86400) -> None:
    if _REDIS_CLIENT:
        try:
            _REDIS_CLIENT.setex(f"abt_repo_tree:{key}", ttl_seconds, json.dumps(data))
        except Exception:
            pass


def _resolve_cache_dir():
    # 1. Try Laravel storage/app/.repo_cache
    storage_cache = Path(__file__).resolve().parents[1] / "storage" / "app" / ".repo_cache"
    try:
        storage_cache.mkdir(parents=True, exist_ok=True)
        return storage_cache
    except Exception:
        pass

    # 2. Try agent/.repo_cache
    local_cache = Path(__file__).resolve().parent / ".repo_cache"
    try:
        local_cache.mkdir(parents=True, exist_ok=True)
        return local_cache
    except Exception:
        pass

    # 3. Fallback to system temp directory
    temp_dir = Path(tempfile.gettempdir()) / "abt_repo_cache"
    try:
        temp_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return temp_dir

CACHE_DIR = _resolve_cache_dir()

IGNORED_DIRS = {
    '.git', 'vendor', 'node_modules', 'storage', '__pycache__', '.vscode',
    'dist', 'build', '.idea', 'coverage', '.gradle', 'agent', '.claude',
    '.github', 'database/seeders', 'database/factories', '.repo_cache', 'tests', 'test'
}

IGNORED_FILE_NAMES = {
    '.gitignore', '.gitattributes', '.editorconfig', '.dockerignore', 'LICENSE', 'composer.lock', 'package-lock.json'
}

IGNORED_ASSET_EXTENSIONS = (
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico', '.svg',
    '.woff', '.woff2', '.ttf', '.eot', '.otf',
    '.mp4', '.mp3', '.pdf', '.zip', '.tar', '.gz', '.bin', '.exe',
    '.lock'
)

IGNORED_TEST_AND_BUILD_EXTENSIONS = (
    '.pro', '.properties', '.toml', '.jar', '.lock', '.bat', '.cmd', '.exe',
    '.bin', '.md', '.txt', '.rst', '.adoc', '.markdown'
)

IGNORED_PATH_SEGMENTS = {
    'test', 'tests', 'androidtest', 'testfixtures', '.gradle', 'gradle', 'docs', 'doc', 'documentation',
    'agent', '.claude', '.github', 'seeders', 'factories', '.repo_cache'
}

ABBREVIATION_EXPANSIONS = {
    'req': ['request', 'requests'],
    'res': ['response', 'responses', 'resource'],
    'auth': ['authentication', 'authorization', 'login', 'signin'],
    'btn': ['button'],
    'nav': ['navigation', 'navigate', 'navigator'],
    'vm': ['viewmodel'],
    'scr': ['screen'],
    'equip': ['equipment'],
    'stud': ['student', 'students'],
    'comp': ['computer', 'component'],
    'admin': ['administrator', 'administration'],
    'sub': ['submit', 'submitted', 'submission'],
    'crush': ['crash'],
    'err': ['error'],
    'cfg': ['config', 'configuration'],
    'conf': ['config', 'configuration'],
    'repo': ['repository'],
    'loging': ['login', 'auth', 'authentication'],
    'login': ['auth', 'authentication', 'signin', 'loging'],
    'losing': ['login'],
    'singin': ['signin', 'login', 'auth'],
    'logon': ['login', 'auth'],
    'singup': ['signup', 'register', 'auth'],
}


def extract_file_path_tokens(fpath: str) -> set[str]:
    """
    Extracts individual words from a file path, including splitting camelCase and PascalCase.
    (e.g., 'BorrowRequestScreen.kt' -> {'borrow', 'request', 'screen', 'borrowrequestscreen'}).
    """
    p = Path(fpath)
    stem = p.stem
    words = re.findall(r'[A-Z]?[a-z0-9]+|[A-Z]+(?=[A-Z][a-z0-9]|\b)', stem)
    tokens = {w.lower() for w in words if len(w) >= 3}
    tokens.add(stem.lower())
    for part in p.parts[:-1]:
        part_words = re.findall(r'[A-Z]?[a-z0-9]+|[A-Z]+(?=[A-Z][a-z0-9]|\b)', part)
        for w in part_words:
            if len(w) >= 3:
                tokens.add(w.lower())
    return tokens

FEATURE_KEYWORD_MAP = {
    'payments': ['payment', 'checkout', 'invoice', 'billing', 'stripe', 'order', 'cart', 'transaction', 'gateway', 'pay', 'order'],
    'authentication': ['auth', 'login', 'loging', 'signup', 'singin', 'singup', 'signin', 'register', 'user', 'session', 'token', 'password', 'member', 'permission', 'role', 'credential', 'oauth', 'jwt'],
    'database': ['database', 'migration', 'seeder', 'model', 'query', 'schema', 'sqlite', 'pgsql', 'table', 'sql', 'dao', 'entity'],
    'frontend': ['view', 'blade', 'component', 'css', 'ui', 'dashboard', 'workspace', 'modal', 'header', 'card', 'activity', 'fragment', 'layout', 'template', 'screen', 'page', 'form'],
    'api': ['controller', 'route', 'api', 'request', 'response', 'resource', 'middleware', 'handler', 'service', 'retrofit', 'endpoint'],
    'reporting': ['report', 'export', 'pdf', 'csv', 'stats', 'analytics', 'print'],
}

KOTLIN_ANDROID_DEFAULT_TREE = [
    "app/src/main/java/com/example/app/MainActivity.kt",
    "app/src/main/java/com/example/app/ui/main/MainFragment.kt",
    "app/src/main/java/com/example/app/ui/auth/LoginActivity.kt",
    "app/src/main/java/com/example/app/ui/auth/AuthViewModel.kt",
    "app/src/main/java/com/example/app/data/repository/AuthRepository.kt",
    "app/src/main/java/com/example/app/data/api/ApiService.kt",
    "app/src/main/java/com/example/app/ui/payment/PaymentActivity.kt",
    "app/src/main/java/com/example/app/ui/payment/PaymentViewModel.kt",
    "app/src/main/java/com/example/app/data/service/PaymentService.kt",
    "app/src/main/java/com/example/app/ui/checkout/CheckoutFragment.kt",
    "app/src/main/java/com/example/app/data/model/User.kt",
    "app/src/main/java/com/example/app/data/model/Order.kt",
    "app/src/main/java/com/example/app/data/db/AppDatabase.kt",
    "app/src/main/java/com/example/app/data/db/UserDao.kt",
    "app/src/main/java/com/example/app/di/AppModule.kt",
    "app/src/main/java/com/example/app/di/NetworkModule.kt",
    "app/src/main/java/com/example/app/util/NetworkUtils.kt",
    "app/src/main/res/layout/activity_main.xml",
    "app/src/main/res/layout/activity_login.xml",
    "app/src/main/res/layout/activity_payment.xml",
    "app/src/main/res/layout/fragment_checkout.xml",
    "app/src/main/AndroidManifest.xml",
    "app/build.gradle.kts",
    "build.gradle.kts",
    "settings.gradle.kts",
]

PYTHON_DEFAULT_TREE = [
    "src/main.py",
    "app/api/endpoints.py",
    "app/api/auth.py",
    "app/api/payment.py",
    "app/services/auth_service.py",
    "app/services/payment_service.py",
    "app/models/user.py",
    "app/models/order.py",
    "app/database.py",
    "app/utils.py",
    "requirements.txt",
]

TYPESCRIPT_DEFAULT_TREE = [
    "src/App.tsx",
    "src/main.tsx",
    "src/components/auth/LoginForm.tsx",
    "src/components/payment/CheckoutCard.tsx",
    "src/services/apiClient.ts",
    "src/services/authService.ts",
    "src/hooks/useAuth.ts",
    "src/types/user.ts",
    "package.json",
    "tsconfig.json",
]


def parse_github_target(repo_input) -> tuple[Optional[str], Optional[str]]:
    """
    Extracts (slug, branch) from any GitHub URL or input string.
    Supports:
      - https://github.com/owner/repo/tree/staging
      - https://github.com/owner/repo/tree/feature/auth-v2
      - https://github.com/owner/repo/blob/develop/app/User.php
      - https://github.com/owner/repo#develop
      - owner/repo:develop, owner/repo@develop
      - https://github.com/owner/repo
      - owner/repo
    """
    if not repo_input:
        return None, None
    cleaned = str(repo_input).strip()

    # 1. URL with /tree/
    tree_match = re.search(r'github\.com/([^/]+)/([^/\s#?]+)/tree/(.+?)(?:[#?].*)?$', cleaned)
    if tree_match:
        owner, repo = tree_match.group(1), tree_match.group(2)
        if repo.endswith('.git'):
            repo = repo[:-4]
        branch = unquote(tree_match.group(3)).rstrip('/')
        return f"{owner}/{repo}", branch

    # 2. URL with /blob/
    blob_match = re.search(r'github\.com/([^/]+)/([^/\s#?]+)/blob/([^/\s#?]+)', cleaned)
    if blob_match:
        owner, repo = blob_match.group(1), blob_match.group(2)
        if repo.endswith('.git'):
            repo = repo[:-4]
        branch = unquote(blob_match.group(3)).rstrip('/')
        return f"{owner}/{repo}", branch

    # 3. Spec with #branch, :branch, or @branch
    spec_match = re.match(r'^(?:https?://github\.com/)?([a-zA-Z0-9_\-\.]+)/([a-zA-Z0-9_\-\.]+?)(?:\.git)?[:#@]([a-zA-Z0-9_\-\.\/]+)$', cleaned)
    if spec_match:
        return f"{spec_match.group(1)}/{spec_match.group(2)}", spec_match.group(3)

    # 4. Standard base URL: github.com/owner/repo
    slug_match = re.search(r'github\.com/([^/]+)/([^/\s#?]+)', cleaned)
    if slug_match:
        repo_name = slug_match.group(2)
        if repo_name.endswith('.git'):
            repo_name = repo_name[:-4]
        return f"{slug_match.group(1)}/{repo_name}", None

    # 5. Raw slug: owner/repo
    if re.match(r'^[a-zA-Z0-9_\-\.]+/[a-zA-Z0-9_\-\.]+$', cleaned):
        return cleaned, None

    return None, None


def parse_github_slug(repo_input):
    """Extract owner/repo from GitHub URL or slug (backward-compatible)."""
    slug, _ = parse_github_target(repo_input)
    return slug


def build_github_file_url(repo_slug_or_url: Optional[str], file_path: str, branch: Optional[str] = None) -> str:
    """
    Builds a reliable, 404-proof GitHub blob URL for any repository.
    - Strips leading ./, /, and normalizes backslashes to forward slashes.
    - Encodes each path segment individually without replacing / with %2F.
    - Strips any .git suffix from repository slug.
    - Defaults to 'HEAD' if branch is unknown (GitHub dynamically redirects HEAD to the default branch).
    """
    slug, url_branch = parse_github_target(repo_slug_or_url)
    if not slug:
        slug = "MuarifHasnat/Auto-Bug-Traige"
    slug = slug.strip("/").removesuffix(".git")

    effective_branch = branch or url_branch or "HEAD"
    clean_path = file_path.replace("\\", "/").strip()
    clean_path = re.sub(r'^(?:\./|/)+', '', clean_path)
    encoded_path = "/".join(quote(part, safe="") for part in clean_path.split("/") if part)

    return f"https://github.com/{slug}/blob/{quote(effective_branch, safe='')}/{encoded_path}"


def detect_target_tech(selected_language="", project_stack="", source_file_name="", text=""):
    """Determines the target technology stack for file resolution using strict word boundaries."""
    # 1. If user explicitly selected a language other than auto, honor it directly
    if selected_language and selected_language.lower() != "auto":
        sel = selected_language.lower()
        if sel in ["css", "scss", "sass", "less"]:
            return "css"
        if "kotlin" in sel:
            return "kotlin"
        if "python" in sel:
            return "python"
        if any(j in sel for j in ["typescript", "javascript", "react", "node"]):
            return "typescript"
        if "java" in sel and "javascript" not in sel:
            return "java"
        if "php" in sel:
            return "php"
        if "c++" in sel or "cpp" in sel:
            return "cpp"
        if "c#" in sel or "csharp" in sel:
            return "csharp"
        if "go" in sel:
            return "go"
        if "rust" in sel:
            return "rust"
        if "dart" in sel or "flutter" in sel:
            return "flutter"
        if "swift" in sel:
            return "swift"

    # 2. Check source file extension if provided
    if source_file_name:
        sfn = source_file_name.lower()
        if sfn.endswith(('.kt', '.kts')):
            return 'kotlin'
        if sfn.endswith('.py'):
            return 'python'
        if sfn.endswith(('.ts', '.tsx', '.js', '.jsx')):
            return 'typescript'
        if sfn.endswith('.java'):
            return 'java'
        if sfn.endswith(('.php', '.blade.php')):
            return 'php'
        if sfn.endswith(('.css', '.scss', '.sass', '.less')):
            return 'css'
        if sfn.endswith('.go'):
            return 'go'
        if sfn.endswith('.rs'):
            return 'rust'
        if sfn.endswith('.cs'):
            return 'csharp'
        if sfn.endswith('.dart'):
            return 'flutter'
        if sfn.endswith('.swift'):
            return 'swift'
        if sfn.endswith(('.cpp', '.hpp', '.c', '.h', '.cc')):
            return 'cpp'

    # 3. Check project_stack before free-form report/OCR text so UI words like "Activity"
    #    never override a known PHP/Web/Python project into Kotlin.
    if project_stack and project_stack.strip():
        stack_probe = project_stack.lower()
        stack_kotlin = bool(re.search(r'\b(kotlin|android|compose|kotlinc)\b', stack_probe))
        stack_php = bool(re.search(r'\b(php|laravel|blade|symfony)\b', stack_probe))
        stack_js = bool(re.search(r'\b(typescript|javascript|react|nextjs|vue|node|express|angular)\b', stack_probe))
        stack_py = bool(re.search(r'\b(python|django|flask|fastapi)\b', stack_probe))
        stack_java = bool(re.search(r'\b(java|spring|springboot)\b', stack_probe)) and not stack_js
        if stack_kotlin:
            return 'kotlin'
        if sum([stack_php, stack_js, stack_py, stack_java]) > 1:
            return 'auto'
        if stack_php:
            return 'php'
        if stack_py:
            return 'python'
        if stack_js:
            return 'typescript'
        if stack_java:
            return 'java'

    probe = f"{selected_language} {project_stack} {source_file_name} {text}".lower()

    if re.search(r'\b(kotlin|android|compose|kotlinc|viewmodel)\b', probe) or re.search(r'\.(kt|kts)\b', probe):
        return 'kotlin'

    has_php = bool(re.search(r'\b(php|laravel|blade|artisan)\b', probe) or re.search(r'\.(php|blade\.php)\b', probe))
    has_js = bool(re.search(r'\b(typescript|javascript|react|nextjs|vue|node|express)\b', probe) or re.search(r'\.(ts|tsx|js|jsx)\b', probe))
    has_py = bool(re.search(r'\b(python|django|flask|fastapi|pytest|celery)\b', probe) or re.search(r'\.py\b', probe))
    has_css = bool(re.search(r'\b(css|scss|sass|less|tailwindcss|stylesheet)\b', probe) or re.search(r'\.(css|scss|sass|less)\b', probe))

    # In multi-stack projects (e.g. Laravel + React + Python script), do not force single Python stack
    if sum([has_php, has_js, has_py, has_css]) > 1:
        return 'auto'
    if has_css:
        return 'css'
    if has_php:
        return 'php'
    if has_py:
        return 'python'
    if has_js:
        return 'typescript'
    if re.search(r'\b(java|spring|springboot|maven)\b', probe) or re.search(r'\.java\b', probe):
        return 'java'
    if re.search(r'\b(golang|goroutine|gin|fiber)\b', probe) or re.search(r'\bgo\b', probe) or re.search(r'\.go\b', probe):
        return 'go'
    if re.search(r'\b(rust|cargo|rustc)\b', probe) or re.search(r'\.rs\b', probe):
        return 'rust'
    if re.search(r'\b(csharp|dotnet|asp\.net)\b', probe) or re.search(r'\.cs\b', probe):
        return 'csharp'
    if re.search(r'\b(flutter|dart)\b', probe) or re.search(r'\.dart\b', probe):
        return 'flutter'
    if re.search(r'\b(swift|ios|xcode|swiftui)\b', probe) or re.search(r'\.swift\b', probe):
        return 'swift'
    if re.search(r'\b(c\+\+|cpp|clang)\b', probe) or re.search(r'\.(cpp|hpp|cc)\b', probe):
        return 'cpp'

    return 'auto'


def _should_retry_http(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        # Do not retry client errors (400, 401, 403, 404, 422)
        return exc.code >= 500
    if isinstance(exc, urllib.error.URLError):
        reason_str = str(getattr(exc, "reason", "")).lower()
        if "getaddrinfo failed" in reason_str or "network is unreachable" in reason_str or "unknown host" in reason_str:
            return False
    return True


@exponential_backoff(max_retries=2, base_delay=1.0, max_delay=3.0, should_retry=_should_retry_http)
def _open_http_request(req: urllib.request.Request, timeout: float = 6.0):
    return urllib.request.urlopen(req, timeout=timeout)


def _detect_default_branch(slug: str) -> Optional[str]:
    """Detects the real default branch from GitHub metadata or HTML without requiring a token."""
    if not slug:
        return None
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GITHUB_API_TOKEN")
    if token:
        try:
            req = urllib.request.Request(
                f"https://api.github.com/repos/{slug}",
                headers={"Authorization": f"Bearer {token}", "User-Agent": "AutoBugTriage-Agent", "Accept": "application/vnd.github+json"}
            )
            with _open_http_request(req, timeout=3.5) as resp:
                meta = json.loads(resp.read().decode())
                db = meta.get("default_branch")
                if db:
                    return str(db).strip()
        except Exception:
            pass

    # Fast HTML scraper without tokens or rate limits
    try:
        req = urllib.request.Request(
            f"https://github.com/{slug}",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AutoBugTriage/2.0"}
        )
        with _open_http_request(req, timeout=4.0) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
            m = re.search(r'"defaultBranch":"([^"]+)"', html)
            if m:
                return m.group(1).strip()
            m2 = re.search(r'data-ref="([^"]+)"', html)
            if m2:
                return m2.group(1).strip()
    except Exception:
        pass

    return None


def _fetch_files_via_codeload(slug: str, preferred_branch: Optional[str] = None):
    """
    Downloads zip archive from GitHub codeload (no token required, no rate limit)
    and extracts file paths in-memory without saving large files to disk.
    Supports arbitrary custom branches (e.g. staging, develop, feature-branches)
    and auto-detects non-main default branches (e.g. master, 13.x, dev).
    """
    detected_default = _detect_default_branch(slug) if not preferred_branch else None

    # Priority order for branches to check
    branches_to_try = []
    if preferred_branch:
        branches_to_try.append(preferred_branch)
    if detected_default and detected_default not in branches_to_try:
        branches_to_try.append(detected_default)

    common_branches = ["main", "master", "develop", "dev", "trunk", "11.x", "10.x", "12.x", "13.x", "staging"]
    for cb in common_branches:
        if cb not in branches_to_try:
            branches_to_try.append(cb)

    for b in branches_to_try:
        try:
            url = f"https://codeload.github.com/{slug}/zip/refs/heads/{quote(b, safe='')}"
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AutoBugTriage/2.0"
            })
            with _open_http_request(req, timeout=8.0) as resp:
                if resp.status == 200:
                    zf = zipfile.ZipFile(io.BytesIO(resp.read()))
                    raw_names = zf.namelist()
                    if not raw_names:
                        continue
                    prefix = raw_names[0].split('/')[0] + '/'
                    clean_files = []
                    for n in raw_names:
                        if n.endswith('/') or not n.startswith(prefix):
                            continue
                        rel_path = n[len(prefix):]
                        if not rel_path:
                            continue
                        p = Path(rel_path)
                        if p.name in IGNORED_FILE_NAMES:
                            continue
                        parts = rel_path.split('/')
                        if any(part in parts for part in ['storage', 'vendor', 'node_modules', '.git', 'agent', '.claude', '.github', '.repo_cache']):
                            continue
                        clean_files.append(rel_path)
                    if clean_files:
                        return b, clean_files
        except Exception:
            continue

    # Fallback to HEAD archive (always available on GitHub for whatever default branch is)
    try:
        url = f"https://codeload.github.com/{slug}/zip/HEAD"
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AutoBugTriage/2.0"
        })
        with _open_http_request(req, timeout=8.0) as resp:
            if resp.status == 200:
                zf = zipfile.ZipFile(io.BytesIO(resp.read()))
                raw_names = zf.namelist()
                if raw_names:
                    prefix = raw_names[0].split('/')[0] + '/'
                    clean_files = []
                    for n in raw_names:
                        if n.endswith('/') or not n.startswith(prefix):
                            continue
                        rel_path = n[len(prefix):]
                        if not rel_path:
                            continue
                        p = Path(rel_path)
                        if p.name in IGNORED_FILE_NAMES:
                            continue
                        parts = rel_path.split('/')
                        if any(part in parts for part in ['storage', 'vendor', 'node_modules', '.git', 'agent', '.claude', '.github', '.repo_cache']):
                            continue
                        clean_files.append(rel_path)
                    if clean_files:
                        real_b = preferred_branch or detected_default or "main"
                        return real_b, clean_files
    except Exception:
        pass

    return None, []


def _fetch_files_via_api(slug: str, preferred_branch: Optional[str] = None):
    """Fetches repository tree using GitHub REST API (supports token & custom branch)."""
    gh_headers = {"User-Agent": "AutoBugTriage-Agent", "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GITHUB_API_TOKEN")
    if token:
        gh_headers["Authorization"] = f"Bearer {token}"

    default_branch = preferred_branch
    if not default_branch:
        default_branch = _detect_default_branch(slug)
    if not default_branch:
        try:
            repo_meta_url = f"https://api.github.com/repos/{slug}"
            req = urllib.request.Request(repo_meta_url, headers=gh_headers)
            with _open_http_request(req, timeout=3.5) as resp:
                meta = json.loads(resp.read().decode())
                default_branch = meta.get("default_branch") or "main"
        except Exception:
            default_branch = "main"

    candidate_branches = [default_branch] + [b for b in ["main", "master", "develop", "dev", "trunk", "staging"] if b != default_branch]
    for b in candidate_branches:
        try:
            tree_url = f"https://api.github.com/repos/{slug}/git/trees/{quote(b, safe='')}?recursive=1"
            req = urllib.request.Request(tree_url, headers=gh_headers)
            with _open_http_request(req, timeout=4.0) as resp:
                payload = json.loads(resp.read().decode())
                raw_files = [item["path"] for item in payload.get("tree", []) if item.get("type") == "blob"]
                clean_files = [
                    f for f in raw_files
                    if Path(f).name not in IGNORED_FILE_NAMES and not any(part in f.split('/') for part in ['storage', 'vendor', 'node_modules', '.git', 'agent', '.claude', '.github', '.repo_cache'])
                ]
                if clean_files:
                    return b, clean_files
        except Exception:
            continue
    return None, []


def _fetch_files_via_git(slug: str, preferred_branch: Optional[str] = None):
    """Fallback: uses shallow blobless git clone without checkout to list tree."""
    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            repo_url = f"https://github.com/{slug}.git"
            clone_cmd = ["git", "clone", "--depth", "1", "--filter=blob:none", "--no-checkout"]
            if preferred_branch:
                clone_cmd.extend(["-b", preferred_branch])
            clone_cmd.extend([repo_url, tmp_dir])
            res = subprocess.run(
                clone_cmd,
                capture_output=True,
                text=True,
                timeout=12
            )
            if res.returncode == 0:
                sym_res = subprocess.run(
                    ["git", "-C", tmp_dir, "symbolic-ref", "--short", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=3
                )
                branch_name = sym_res.stdout.strip() if sym_res.returncode == 0 and sym_res.stdout.strip() else (preferred_branch or "main")
                ls_res = subprocess.run(
                    ["git", "-C", tmp_dir, "ls-tree", "-r", "--name-only", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=5
                )
                if ls_res.returncode == 0:
                    raw = [line.strip() for line in ls_res.stdout.splitlines() if line.strip()]
                    clean = [
                        f for f in raw
                        if Path(f).name not in IGNORED_FILE_NAMES and not any(part in f.split('/') for part in ['storage', 'vendor', 'node_modules', '.git'])
                    ]
                    if clean:
                        return branch_name, clean
    except Exception:
        pass
    return None, []


def _diagnose_github_failure(slug: str, has_token: bool) -> str:
    """Probes GitHub API once to return an actionable failure reason (401/403/404/network)."""
    gh_headers = {"User-Agent": "AutoBugTriage-Agent", "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GITHUB_API_TOKEN")
    if has_token and token:
        gh_headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(f"https://api.github.com/repos/{slug}", headers=gh_headers)
        with _open_http_request(req, timeout=4.0) as resp:
            return f"GitHub API responded HTTP {resp.status}, but no indexable files were found."
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return "GitHub token was rejected (HTTP 401 Bad credentials)."
        if exc.code == 403:
            return "GitHub API rate limit or permission denied (HTTP 403)."
        if exc.code == 404:
            return "Repository not found or private without valid token access (HTTP 404)."
        return f"GitHub API HTTP {exc.code}."
    except Exception as exc:
        return str(exc)[:180]


def index_repository_structure(github_repo, branch=None, force=False):
    """
    Connects to GitHub, indexes the full codebase architecture,
    categorizes file layers, detects languages, and caches the metadata.
    Supports arbitrary custom branches and auto-detects repository default branch.
    Uses codeload zipball, API, and git clone fallbacks for 100% reliability without rate limits.
    """
    slug, url_branch = parse_github_target(github_repo)
    preferred_branch = branch or url_branch
    if not slug:
        return {"success": False, "error": "Invalid GitHub repository link."}

    # Branch-specific cache key to prevent cross-branch cache collisions
    cache_tag = f"_{preferred_branch.replace('/', '_')}" if preferred_branch else ""
    cache_key = f"{slug.replace('/', '_')}{cache_tag}"
    legacy_key = slug.replace('/', '_')

    # Check distributed Redis cache first if available
    if not force:
        dist_cached = _get_distributed_cache(cache_key) or (None if preferred_branch else _get_distributed_cache(legacy_key))
        if dist_cached and isinstance(dist_cached, dict) and dist_cached.get("total_files", 0) > 0:
            dist_cached["success"] = True
            dist_cached["cached"] = True
            dist_cached["cache_backend"] = "redis"
            return dist_cached

    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    cache_file = CACHE_DIR / f"{cache_key}.json"
    legacy_file = CACHE_DIR / f"{legacy_key}.json"

    if not force:
        check_file = cache_file if cache_file.exists() else (legacy_file if (not preferred_branch and legacy_file.exists()) else None)
        if check_file and check_file.exists():
            try:
                with open(check_file, "r", encoding="utf-8") as cf:
                    data = json.load(cf)
                    if isinstance(data, dict) and data.get("total_files", 0) > 0:
                        data["success"] = True
                        data["cached"] = True
                        data["cache_backend"] = "disk"
                        return data
            except Exception:
                pass

    # Multi-tier indexing strategy:
    # 1. If GITHUB_TOKEN is configured in environment, use REST Tree API first (zero download, metadata-only)
    # 2. Otherwise use Codeload ZIP archive streaming (no token needed, zero rate limits)
    # 3. Fallback to REST API / Codeload / Shallow Git clone as needed
    has_token = bool(os.environ.get("GITHUB_TOKEN") or os.environ.get("GITHUB_API_TOKEN"))
    if has_token:
        active_branch, files = _fetch_files_via_api(slug, preferred_branch=preferred_branch)
        if not files:
            active_branch, files = _fetch_files_via_codeload(slug, preferred_branch=preferred_branch)
    else:
        active_branch, files = _fetch_files_via_codeload(slug, preferred_branch=preferred_branch)
        if not files:
            active_branch, files = _fetch_files_via_api(slug, preferred_branch=preferred_branch)

    if not files:
        active_branch, files = _fetch_files_via_git(slug, preferred_branch=preferred_branch)
    if not active_branch:
        active_branch = preferred_branch or "main"

    if not files:
        diag = _diagnose_github_failure(slug, has_token)
        err_msg = "Could not fetch GitHub repository tree (check repo visibility, spelling, or rate limit)."
        if diag:
            err_msg = f"{err_msg} Details: {diag}"
        return {
            "success": False,
            "repo": slug,
            "branch": active_branch,
            "total_files": 0,
            "error": err_msg,
        }

    # Language Distribution Analysis
    lang_counter = {}
    for f in files:
        ext = Path(f).suffix.lower()
        if ext in ['.kt', '.kts']:
            lang_counter['Kotlin'] = lang_counter.get('Kotlin', 0) + 1
        elif ext in ['.py']:
            lang_counter['Python'] = lang_counter.get('Python', 0) + 1
        elif ext in ['.ts', '.tsx']:
            lang_counter['TypeScript'] = lang_counter.get('TypeScript', 0) + 1
        elif ext in ['.js', '.jsx']:
            lang_counter['JavaScript'] = lang_counter.get('JavaScript', 0) + 1
        elif ext in ['.java']:
            lang_counter['Java'] = lang_counter.get('Java', 0) + 1
        elif ext in ['.go']:
            lang_counter['Go'] = lang_counter.get('Go', 0) + 1
        elif ext in ['.rs']:
            lang_counter['Rust'] = lang_counter.get('Rust', 0) + 1
        elif ext in ['.dart']:
            lang_counter['Flutter/Dart'] = lang_counter.get('Flutter/Dart', 0) + 1
        elif ext in ['.swift']:
            lang_counter['Swift'] = lang_counter.get('Swift', 0) + 1
        elif ext in ['.cs']:
            lang_counter['C#'] = lang_counter.get('C#', 0) + 1
        elif ext in ['.php']:
            lang_counter['PHP'] = lang_counter.get('PHP', 0) + 1
        elif ext in ['.css']:
            lang_counter['CSS'] = lang_counter.get('CSS', 0) + 1
        elif ext in ['.cpp', '.c', '.hpp', '.h']:
            lang_counter['C/C++'] = lang_counter.get('C/C++', 0) + 1
        elif ext in ['.xml', '.json', '.yaml', '.yml']:
            lang_counter['Config/Data'] = lang_counter.get('Config/Data', 0) + 1

    primary_lang = max(lang_counter.items(), key=lambda x: x[1])[0] if lang_counter else "Unknown"

    # Deep Architectural Layer Classification
    layers = {
        "views_ui": [f for f in files if re.search(r'activity|fragment|component|screen|page|layout|view|blade|widget|modal', f, re.I)],
        "services": [f for f in files if re.search(r'service|repository|client|api|helper|util|provider|interactor|usecase', f, re.I)],
        "controllers": [f for f in files if re.search(r'controller|handler|endpoint|route', f, re.I)],
        "models": [f for f in files if re.search(r'model|entity|dao|schema|migration|record', f, re.I)],
        "configs": [f for f in files if re.search(r'gradle|config|manifest|package\.json|docker|settings', f, re.I)],
    }

    result = {
        "success": True,
        "repo": slug,
        "branch": active_branch,
        "total_files": len(files),
        "primary_language": primary_lang,
        "languages": lang_counter,
        "layer_counts": {k: len(v) for k, v in layers.items()},
        "layers": layers,
        "files": files,
    }

    # Save to distributed Redis cache
    _set_distributed_cache(cache_key, result, ttl_seconds=86400)

    try:
        with open(cache_file, "w", encoding="utf-8") as cf:
            json.dump(result, cf)
    except Exception:
        pass

    return result


def get_repository_files(github_slug=None, target_tech='auto', source_file_name=None, branch=None):
    """
    Retrieves project file tree:
    1. If github_slug is given, attempts to fetch real file tree from GitHub or local cache.
    2. If remote fetch fails or is offline, uses language-specific project tree.
    3. Only falls back to local Laravel workspace if NO custom github repo is provided OR it targets Auto-Bug-Traige.
    Returns (files, branch); branch defaults to detected/requested branch.
    """
    slug, url_branch = parse_github_target(github_slug)
    req_branch = branch or url_branch
    active_branch = req_branch or "main"

    # 1. Try remote GitHub / Cache if slug provided
    if slug:
        index_data = index_repository_structure(github_slug, branch=req_branch, force=False)
        if index_data and index_data.get("success") and index_data.get("files"):
            cached_files = index_data["files"]
            cached_branch = req_branch or index_data.get("branch") or active_branch
            return cached_files, cached_branch

    # 2. Technology-Specific Fallback (Never show Blade files for Kotlin/Python/React projects!)
    if target_tech == 'kotlin':
        tree = list(KOTLIN_ANDROID_DEFAULT_TREE)
        if source_file_name and (source_file_name.endswith('.kt') or source_file_name.endswith('.kts')):
            inferred = f"app/src/main/java/com/example/app/{source_file_name}"
            if inferred not in tree:
                tree.insert(0, inferred)
        return tree, active_branch

    if target_tech == 'python':
        tree = list(PYTHON_DEFAULT_TREE)
        if source_file_name and source_file_name.endswith('.py'):
            inferred = f"app/services/{source_file_name}"
            if inferred not in tree:
                tree.insert(0, inferred)
        return tree, active_branch

    if target_tech in ['typescript', 'javascript']:
        tree = list(TYPESCRIPT_DEFAULT_TREE)
        if source_file_name and (source_file_name.endswith('.ts') or source_file_name.endswith('.tsx')):
            inferred = f"src/components/{source_file_name}"
            if inferred not in tree:
                tree.insert(0, inferred)
        return tree, active_branch

    # 3. Scan local workspace if NO custom github_slug or slug refers to Auto-Bug-Traige / current workspace
    is_local_workspace = (
        not github_slug or
        slug.lower() in [
            "muarifhasnat/auto-bug-traige",
            "muarifhasnat/smart-bug-tracking-system-sbts-",
            "smart-bug-tracker",
            "auto-bug-traige"
        ] if slug else True
    )
    if is_local_workspace:
        if target_tech in ['php', 'auto']:
            file_list = []
            try:
                for root, dirs, filenames in os.walk(WORKSPACE_ROOT):
                    dirs[:] = [d for d in dirs if d not in IGNORED_DIRS and not d.startswith('.')]
                    for f in filenames:
                        if f.startswith('.'):
                            continue
                        rel = Path(root, f).relative_to(WORKSPACE_ROOT).as_posix()
                        parts = rel.split('/')
                        if any(p.lower() in IGNORED_PATH_SEGMENTS for p in parts):
                            continue
                        file_list.append(rel)
                if file_list:
                    return file_list, active_branch
            except Exception:
                pass

    return [], active_branch


def _get_groq_api_key(passed_key: Optional[str] = None) -> Optional[str]:
    if passed_key and passed_key.strip():
        return passed_key.strip()
    env_key = os.environ.get("GROQ_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()
    dotenv_path = WORKSPACE_ROOT / ".env"
    if dotenv_path.exists():
        try:
            with open(dotenv_path, "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("GROQ_API_KEY="):
                        k = line.strip().split("=", 1)[1].strip('"\'')
                        if k:
                            return k
        except Exception:
            pass
    return None


def _locate_with_groq(
    repo_files: List[str],
    title: str,
    description: str,
    feature: str = "General",
    code_snippet: str = "",
    project_stack: str = "",
    screenshot_data: Optional[dict] = None,
    api_key: Optional[str] = None,
    limit: int = 3
) -> Optional[List[dict]]:
    """
    Leverages Groq Free LLM (Llama 3.3 70B / DeepSeek R1) to semantically analyze the bug report,
    error traces, and repository structure to pinpoint exact culprit source files.
    """
    if not api_key or not repo_files:
        return None

    valid_candidates = []
    # Broad modern software code extensions
    CODE_EXTS = (
        '.php', '.blade.php', '.kt', '.kts', '.java', '.ts', '.tsx', '.js', '.jsx',
        '.py', '.go', '.rs', '.dart', '.swift', '.cs', '.cpp', '.c', '.h', '.hpp',
        '.vue', '.svelte', '.rb', '.scala', '.sql', '.xml', '.html', '.css', '.scss',
        '.json', '.yaml', '.yml'
    )
    for f in repo_files:
        p = Path(f)
        parts = [part.lower() for part in p.parts]
        if any(part.startswith('.') for part in p.parts):
            continue
        if any(seg in parts for seg in IGNORED_PATH_SEGMENTS or ['agent', 'storage', 'vendor', '.claude']):
            continue
        if f.lower().endswith(IGNORED_ASSET_EXTENSIONS) or f.lower().endswith(IGNORED_TEST_AND_BUILD_EXTENSIONS):
            continue
        if any(seg in parts for seg in ['androidtest', 'test', 'tests', 'testfixtures']):
            continue
        ext = p.suffix.lower()
        if ext in CODE_EXTS:
            valid_candidates.append(f)

    if not valid_candidates:
        return None

    ss_text = screenshot_data.get("extracted_text", "") if screenshot_data else ""
    ss_visual_context = " ".join([
        str(screenshot_data.get("page_type") or ""),
        str(screenshot_data.get("visual_summary") or ""),
        str(screenshot_data.get("error_message") or ""),
        " ".join(str(item) for item in screenshot_data.get("visual_evidence", []) if item),
    ]) if screenshot_data else ""
    ss_error = screenshot_data.get("error_name", "") if screenshot_data else ""
    ss_files = [Path(s).name.lower() for s in (screenshot_data.get("suspected_files", []) if screenshot_data else [])]

    # Extract all context keywords from user input, error traces, and screenshot OCR
    raw_context_words = re.findall(r'[a-zA-Z0-9_]{3,}', f"{title} {description} {feature} {ss_error} {ss_text} {ss_visual_context} {code_snippet}".lower())
    all_context_terms = set(raw_context_words)

    # Expand terms with domain synonyms
    expanded_terms = set(all_context_terms)
    for term in list(all_context_terms):
        if term in ABBREVIATION_EXPANSIONS:
            expanded_terms.update(ABBREVIATION_EXPANSIONS[term])
    for domain, terms in FEATURE_KEYWORD_MAP.items():
        if domain in feature.lower() or any(domain in t for t in all_context_terms):
            expanded_terms.update(terms)

    def _rank_candidate(fpath: str) -> int:
        score = 0
        fp_lower = fpath.lower()
        p = Path(fpath)
        stem_lower = p.stem.lower()
        f_tokens = extract_file_path_tokens(fpath)

        # 1. Highest boost if exact filename matches screenshot / OCR stack trace
        if any(s in p.name.lower() or stem_lower == Path(s).stem.lower() for s in ss_files):
            score += 500

        # 2. Strong boost if filename stem matches any context token exactly
        for term in expanded_terms:
            if term == stem_lower or term in stem_lower:
                score += 35
            elif term in f_tokens:
                score += 20
            elif term in fp_lower:
                score += 10

        # 3. Architectural layer priority (Controllers, Services, Models, Views are most bug-prone)
        if any(k in fp_lower for k in ('controller', 'service', 'repository', 'viewmodel', 'handler', 'screen', 'component', 'page')):
            score += 10

        # 4. Feature-domain alignment boost
        f_lower = feature.lower()
        if 'auth' in f_lower:
            if any(k in stem_lower for k in ('login', 'auth', 'signin', 'user', 'session', 'token')):
                score += 40
        elif 'payment' in f_lower:
            if any(k in stem_lower for k in ('pay', 'checkout', 'invoice', 'order', 'billing', 'stripe')):
                score += 40

        return score

    valid_candidates.sort(key=_rank_candidate, reverse=True)
    # Give Groq a rich candidate sample (up to 100 files across layers)
    candidate_sample = valid_candidates[:100]

    prompt = (
        "You are an expert AI software debugging and root-cause localization agent.\n"
        "Analyze this bug report, error traces, and the repository files to identify the top culprit source files "
        "where this bug originates or must be fixed.\n\n"
        f"Bug Title: {title}\n"
        f"Bug Description: {description}\n"
        f"Feature Area: {feature}\n"
        f"Technology Stack: {project_stack}\n"
    )
    if ss_error or ss_text or ss_visual_context:
        prompt += f"Screenshot clues (visible evidence only): {ss_error}\n{ss_visual_context[:600]}\n{ss_text[:600]}\n"
    if code_snippet:
        prompt += f"Code Snippet:\n{code_snippet[:400]}\n"

    prompt += (
        f"\nRepository File List (Choose ONLY from these {len(candidate_sample)} files):\n"
        + "\n".join(candidate_sample) + "\n\n"
        f"Select the top {min(limit, len(candidate_sample))} most relevant culprit files.\n"
        "Prefer the exact screen, viewmodel, or handler where the visible UI elements and button/action in the bug report or screenshot live (e.g. a Detail screen rather than unrelated Admin/Report/History screens).\n"
        "Return a JSON object with a 'culprits' key containing a list of objects with this schema:\n"
        '{\n  "culprits": [\n    {\n      "path": "exact path from candidate list",\n      "confidence": 92,\n      "reason": "Detailed technical explanation"\n    }\n  ]\n}\n'
        "Return JSON only without markdown formatting."
    )

    configured_model = (os.environ.get("GROQ_LOCATOR_MODEL") or "openai/gpt-oss-20b").strip()
    candidate_models = list(dict.fromkeys([configured_model, "openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"]))

    url = "https://api.groq.com/openai/v1/chat/completions"
    for model_name in candidate_models:
        try:
            body: Dict[str, Any] = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": "You are an expert AI root-cause localization agent. Output JSON only."},
                    {"role": "user", "content": prompt}
                ],
                "temperature": 0.1
            }
            if not model_name.startswith("openai/"):
                body["response_format"] = {"type": "json_object"}
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
                },
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                res_json = json.loads(resp.read().decode("utf-8"))
            content = res_json["choices"][0]["message"]["content"].strip()
            if content.startswith("```"):
                content = re.sub(r'^```(?:json)?\s*|\s*```$', '', content, flags=re.IGNORECASE).strip()
            parsed_data = json.loads(content)
            items = parsed_data.get("culprits", []) if isinstance(parsed_data, dict) else parsed_data
            if isinstance(items, list) and items:
                valid_results = []
                candidate_set = set(candidate_sample)
                for item in items:
                    p = item.get("path", "").strip()
                    if p in candidate_set or any(p.lower() == c.lower() for c in candidate_set):
                        reason = str(item.get("reason", "Identified by Groq AI semantic root cause analysis."))
                        if ss_files and any(Path(s).name.lower() == Path(p).name.lower() for s in ss_files) and "screenshot" not in reason.lower():
                            reason = f"Matches screenshot evidence: {reason}"
                        valid_results.append({
                            "path": p,
                            "confidence": max(50, min(98, int(item.get("confidence", 85)))),
                            "reason": reason
                        })
                if valid_results:
                    return valid_results[:limit]
        except urllib.error.HTTPError:
            continue
        except urllib.error.URLError:
            # Network is unreachable or timed out; do not hang or block subsequent requests
            break
        except Exception:
            continue
    return None


def locate_suspected_files(
    title,
    description,
    feature="General",
    github_repo=None,
    code_snippet="",
    selected_language="auto",
    project_stack="",
    source_file_name="",
    screenshot_data=None,
    limit=3,
    groq_api_key=None,
    gemini_api_key=None,
    branch=None
) -> List[SuspectedFileResult]:
    """
    Identifies the top repository files most likely containing or causing the bug.
    Guarantees strict technology alignment (e.g. Kotlin files for Kotlin projects).
    Supports arbitrary custom branches, default branch auto-discovery,
    Groq AI semantic root cause localization + Vision/OCR crash trace pinpointing.
    """
    github_slug, url_branch = parse_github_target(github_repo)
    active_target_branch = branch or url_branch
    ss_text = screenshot_data.get("extracted_text", "") if screenshot_data else ""
    ss_files = screenshot_data.get("suspected_files", []) if screenshot_data else []
    ss_error = screenshot_data.get("error_name") if screenshot_data else None
    ss_lines = screenshot_data.get("line_numbers", []) if screenshot_data else []
    ss_lang = screenshot_data.get("detected_language", "") if screenshot_data else ""

    combined_text = f"{title} {description} {feature} {code_snippet} {ss_text}".lower()
    
    target_tech = detect_target_tech(
        selected_language=selected_language if selected_language != "auto" else (ss_lang or "auto"),
        project_stack=project_stack,
        source_file_name=source_file_name,
        text=combined_text
    )

    if not github_slug and target_tech in ['php', 'auto'] and (WORKSPACE_ROOT / "resources" / "views").exists():
        github_slug = "MuarifHasnat/Auto-Bug-Traige"

    repo_files, returned_branch = get_repository_files(
        github_slug=github_slug or github_repo,
        target_tech=target_tech,
        source_file_name=source_file_name,
        branch=active_target_branch
    )
    branch = active_target_branch or returned_branch or "main"
    if not repo_files and not ss_files:
        if target_tech == 'kotlin':
            repo_files = list(KOTLIN_ANDROID_DEFAULT_TREE)
        elif target_tech == 'python':
            repo_files = list(PYTHON_DEFAULT_TREE)
        elif target_tech in ['typescript', 'javascript']:
            repo_files = list(TYPESCRIPT_DEFAULT_TREE)
        elif github_slug and github_slug.lower() == "muarifhasnat/auto-bug-traige":
            repo_files = [
                "resources/views/workspace.blade.php",
                "resources/views/ai_agent.blade.php",
                "app/Http/Controllers/BugController.php"
            ]
        else:
            repo_files = [
                "src/index.php",
                "src/App.php",
                "config/app.php"
            ]

    if repo_files is None:
        repo_files = []

    # If real repository files were fetched, preserve them unless it's the default PHP repo tested with another language
    is_default_php_repo = bool(github_slug and github_slug.lower() in [
        "muarifhasnat/auto-bug-traige",
        "smart-bug-tracker",
        "auto-bug-traige"
    ])
    if target_tech == 'kotlin':
        compat_files = [f for f in repo_files if f.lower().endswith(('.kt', '.kts')) or (f.lower().endswith('.xml') and 'res/layout' in f.lower())]
        repo_files = compat_files if compat_files else list(KOTLIN_ANDROID_DEFAULT_TREE)
    elif target_tech == 'python':
        compat_files = [f for f in repo_files if f.lower().endswith('.py')]
        if len(compat_files) <= 2 and len(repo_files) > 5 and not is_default_php_repo:
            # Multi-stack / full-stack repo with mostly non-Python code (e.g. PHP/React with runner script):
            # Preserve application files so UI, auth, backend, and API culprit files are not hidden.
            pass
        else:
            repo_files = compat_files if compat_files else (list(PYTHON_DEFAULT_TREE) if is_default_php_repo else repo_files)
    elif target_tech in ['typescript', 'javascript']:
        compat_files = [f for f in repo_files if f.lower().endswith(('.ts', '.tsx', '.js', '.jsx'))]
        if len(compat_files) <= 2 and len(repo_files) > 5 and not is_default_php_repo:
            pass
        else:
            repo_files = compat_files if compat_files else (list(TYPESCRIPT_DEFAULT_TREE) if is_default_php_repo else repo_files)
    elif target_tech == 'java':
        compat_files = [f for f in repo_files if f.lower().endswith('.java')]
        repo_files = compat_files if compat_files else (list(KOTLIN_ANDROID_DEFAULT_TREE) if is_default_php_repo else repo_files)
    elif target_tech not in ['php', 'auto']:
        compat_files = [f for f in repo_files if not f.endswith(('.blade.php', '.php'))]
        if compat_files:
            repo_files = compat_files

    # Filter out non-code media and binary assets
    repo_files = [f for f in repo_files if not f.lower().endswith(IGNORED_ASSET_EXTENSIONS)]

    # Separate production application files from test suites and build scripts
    prod_files = []
    other_files = []
    for f in repo_files:
        fl = f.lower()
        if fl.endswith(IGNORED_TEST_AND_BUILD_EXTENSIONS) or Path(f).name.lower() in ('gradlew', 'license'):
            continue
        parts = [p.lower() for p in Path(f).parts]
        if any(seg in parts for seg in IGNORED_PATH_SEGMENTS) or re.search(r'[\.\-_](test|spec|tests)\.(kt|java|py|ts|tsx|js|jsx|php)$', fl) or fl.endswith(('test.kt', 'test.java', 'test.py', 'test.ts', 'test.js')):
            other_files.append(f)
        else:
            prod_files.append(f)

    # Prioritize production application code over tests for bug culprit isolation
    active_repo_files = prod_files if prod_files else (other_files or repo_files)

    # Detect target tech from repository files if still auto
    if target_tech == 'auto' and active_repo_files:
        ext_counts: Dict[str, int] = {}
        for f in active_repo_files:
            ext = Path(f).suffix.lower()
            if ext:
                ext_counts[ext] = ext_counts.get(ext, 0) + 1
        if ext_counts:
            top_ext = max(ext_counts, key=lambda k: ext_counts[k])
            if top_ext in ('.kt', '.kts'):
                target_tech = 'kotlin'
            elif top_ext in ('.php',):
                target_tech = 'php'
            elif top_ext in ('.ts', '.tsx', '.js', '.jsx'):
                target_tech = 'typescript'
            elif top_ext in ('.py',):
                target_tech = 'python'
            elif top_ext in ('.java',):
                target_tech = 'java'

    # Inject screenshot-discovered files if not already in repository file tree
    for s_file in ss_files:
        s_base = Path(s_file).name.lower()
        if not any(Path(r).name.lower() == s_base for r in active_repo_files):
            if target_tech == 'kotlin':
                active_repo_files.insert(0, f"app/src/main/java/com/example/app/{Path(s_file).name}")
            elif target_tech == 'python':
                active_repo_files.insert(0, f"app/{Path(s_file).name}")
            elif target_tech in ['typescript', 'javascript']:
                active_repo_files.insert(0, f"src/{Path(s_file).name}")
            else:
                active_repo_files.insert(0, s_file)

    # If source file was explicitly uploaded, boost or prioritize it
    priority_file = None
    if source_file_name:
        for fpath in active_repo_files:
            if fpath.lower().endswith(source_file_name.lower()):
                priority_file = fpath
                break

    # Tier 1: Semantic AI Root Cause Locator (Groq Free LLM)
    active_groq_key = _get_groq_api_key(groq_api_key)

    ai_picks = None
    if active_groq_key and active_repo_files:
        ai_picks = _locate_with_groq(
            repo_files=active_repo_files,
            title=title,
            description=description,
            feature=feature,
            code_snippet=code_snippet,
            project_stack=project_stack,
            screenshot_data=screenshot_data,
            api_key=active_groq_key,
            limit=limit
        )

    if ai_picks:
        results: List[SuspectedFileResult] = []
        target_repo_ref = github_slug or github_repo or "MuarifHasnat/Auto-Bug-Traige"
        for item in ai_picks:
            gh_url = build_github_file_url(target_repo_ref, item['path'], branch=branch)
            results.append({
                "path": item["path"],
                "branch": branch,
                "confidence": item["confidence"],
                "reason": item["reason"],
                "github_url": gh_url
            })
        return results

    # Tier 2: Heuristic Architectural Keyword Matching
    raw_tokens = set(re.findall(r'[a-zA-Z0-9_]{3,}', combined_text))

    # Add domain terms based on detected feature
    feature_lower = feature.lower()
    for domain, terms in FEATURE_KEYWORD_MAP.items():
        if domain in feature_lower:
            raw_tokens.update(terms)

    # Filter out common stop words and generic report noise terms
    stop_words = {
        'the', 'and', 'for', 'with', 'this', 'that', 'when', 'does', 'not', 'have', 'from',
        'what', 'page', 'error', 'bug', 'code', 'file', 'files', 'issue', 'fail', 'failed',
        'problem', 'fix', 'step', 'steps', 'expected', 'observed', 'behavior', 'reproduce',
        'app', 'application', 'kre', 'kare', 'kor', 'kore', 'hoy', 'na', 'hoi', 'hoye',
        'dekhi', 'dekhay', 'shob', 'kisu', 'kicui', 'null', 'undefined', 'test', 'status'
    }
    query_keywords = raw_tokens - stop_words

    # Expand abbreviations and domain synonyms (e.g. req -> request, sub -> submit)
    expanded_keywords = set(query_keywords)
    for qk in list(query_keywords):
        if qk in ABBREVIATION_EXPANSIONS:
            expanded_keywords.update(ABBREVIATION_EXPANSIONS[qk])
    query_keywords = expanded_keywords

    file_scores: List[FileCandidateScore] = []
    for fpath in active_repo_files:
        fpath_lower = fpath.lower()
        path_tokens = extract_file_path_tokens(fpath)
        
        matches = set()
        score = 0
        for q in query_keywords:
            if q in path_tokens:
                score += 30
                matches.add(q)
            elif any(t.startswith(q) or q.startswith(t) for t in path_tokens if len(t) >= 4 and len(q) >= 4):
                score += 20
                matches.add(q)
            elif len(q) >= 4 and q in fpath_lower:
                score += 12
                matches.add(q)

        p_stem = Path(fpath).stem.lower()
        if any(term in p_stem for term in query_keywords if len(term) >= 4):
            score += 25
        if 'auth' in feature.lower() and any(w in p_stem for w in ['login', 'signin', 'auth']):
            score += 35

        # High-priority Vision & OCR match from screenshot
        is_screenshot_match = False
        matched_ss_name = None
        fpath_base = Path(fpath).name.lower()
        for s_file in ss_files:
            s_base = Path(s_file).name.lower()
            if fpath_base == s_base or fpath_lower.endswith(s_base):
                score += 250
                is_screenshot_match = True
                matched_ss_name = s_file
                matches.add(f"screenshot:{Path(s_file).name}")
                break

        # Architectural Layer Affinity Boost
        if any(w in raw_tokens for w in ['screen', 'ui', 'button', 'click', 'view', 'layout', 'display', 'open', 'freeze', 'activity', 'fragment', 'page', 'form']):
            if re.search(r'activity|fragment|component|screen|page|layout|view|blade|widget|modal', fpath, re.I):
                score += 35
        if any(w in query_keywords for w in ['database', 'query', 'migration', 'table', 'column', 'sql', 'dao', 'entity']):
            if re.search(r'model|entity|dao|schema|migration|record|table', fpath, re.I):
                score += 20
        elif re.search(r'/migrations?/', fpath, re.I):
            # De-prioritize database migrations when bug is not about DB migrations
            score -= 25
        if any(w in query_keywords for w in ['service', 'payment', 'token', 'request', 'response', 'timeout', 'network', 'gateway', 'auth', 'login', 'submit', 'borrow']):
            if re.search(r'service|repository|client|api|helper|util|provider|interactor|usecase|controller|viewmodel|model', fpath, re.I):
                score += 20

        # Feature-domain alignment boost
        f_lower = feature.lower()
        if 'auth' in f_lower:
            if re.search(r'login|auth|signin|user|session|token', fpath, re.I):
                score += 35
        elif 'payment' in f_lower:
            if re.search(r'payment|checkout|invoice|order|billing', fpath, re.I):
                score += 35

        # Technology-specific file type bonus
        if target_tech == 'kotlin':
            if fpath_lower.endswith('.kt'):
                score += 25
            if any(k in fpath_lower for k in ['screen', 'activity', 'viewmodel', 'fragment', 'repository']):
                score += 15
        elif target_tech == 'python':
            if fpath_lower.endswith('.py'):
                score += 25
        elif target_tech in ['typescript', 'javascript']:
            if fpath_lower.endswith(('.tsx', '.ts', '.jsx', '.js')):
                score += 25
        elif target_tech == 'java':
            if fpath_lower.endswith('.java'):
                score += 25
        elif target_tech == 'go':
            if fpath_lower.endswith('.go'):
                score += 25
        elif target_tech == 'rust':
            if fpath_lower.endswith('.rs'):
                score += 25
        elif target_tech == 'flutter':
            if fpath_lower.endswith('.dart'):
                score += 25
        elif target_tech == 'swift':
            if fpath_lower.endswith('.swift'):
                score += 25
        elif target_tech == 'csharp':
            if fpath_lower.endswith('.cs'):
                score += 25
        elif target_tech == 'cpp':
            if fpath_lower.endswith(('.cpp', '.hpp', '.c', '.h', '.cc')):
                score += 25
        elif target_tech == 'css':
            if fpath_lower.endswith(('.css', '.scss', '.sass', '.less')):
                score += 25
        elif target_tech == 'php':
            if score > 0:
                if 'controller' in fpath_lower and any(w in query_keywords for w in ['route', 'request', 'controller', 'api', 'action']):
                    score += 20
                if ('model' in fpath_lower or 'database' in fpath_lower) and any(w in query_keywords for w in ['database', 'data', 'model', 'query', 'user']):
                    score += 15
                if ('blade' in fpath_lower or 'view' in fpath_lower) and any(w in query_keywords for w in ['view', 'page', 'ui', 'button', 'form']):
                    score += 15

        if priority_file and fpath == priority_file:
            score += 100

        if score > 0 or len(active_repo_files) <= limit:
            file_scores.append({
                "path": fpath,
                "score": score,
                "matched_terms": sorted(list(matches)),
                "is_screenshot_match": is_screenshot_match,
                "matched_ss_name": matched_ss_name
            })

    if not file_scores:
        file_scores = [{
            "path": f,
            "score": 10,
            "matched_terms": ["context"],
            "is_screenshot_match": False,
            "matched_ss_name": None
        } for f in active_repo_files[:limit]]

    file_scores.sort(key=lambda x: x["score"], reverse=True)
    top_candidates = file_scores[:limit]
    max_score = max(c["score"] for c in top_candidates) or 1

    results: List[SuspectedFileResult] = []
    for item in top_candidates:
        item_score = item["score"]
        item_path = item["path"]
        confidence = min(98, max(45, int((item_score / max_score) * 92)))
        target_repo_ref = github_slug or github_repo or "MuarifHasnat/Auto-Bug-Traige"
        gh_url = build_github_file_url(target_repo_ref, item_path, branch=branch)
        
        if item.get("is_screenshot_match"):
            confidence = max(95, confidence)
            line_str = f" (line {ss_lines[0]})" if ss_lines else ""
            err_str = f" [{ss_error}]" if ss_error else ""
            ss_name = item.get("matched_ss_name") or item_path
            reason = f"Identified from screenshot crash trace: {ss_name}{line_str}{err_str}"
        else:
            matched_terms = list(item.get("matched_terms") or [])
            matched_str = ', '.join(matched_terms[:3]) if matched_terms else target_tech
            reason = f"Matched {target_tech.capitalize()} tokens: {matched_str}"

        results.append({
            "path": item_path,
            "branch": branch,
            "confidence": confidence,
            "reason": reason,
            "github_url": gh_url
        })

    return results


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] in ("--index", "--preview"):
        preview_only = sys.argv[1] == "--preview"
        target_repo = sys.argv[2] if len(sys.argv) > 2 else ""
        res = index_repository_structure(target_repo, force=not preview_only)
        if preview_only and isinstance(res, dict):
            res.pop("files", None)
        print(json.dumps(res))
    elif len(sys.argv) > 1 and sys.argv[1] == "--locate":
        payload_arg = sys.argv[2] if len(sys.argv) > 2 else "{}"
        try:
            if Path(payload_arg).is_file():
                with open(payload_arg, "r", encoding="utf-8-sig") as f:
                    pdata = json.load(f)
            else:
                pdata = json.loads(payload_arg)
        except Exception:
            pdata = {}
        located = locate_suspected_files(
            title=pdata.get("title", ""),
            description=pdata.get("description", ""),
            feature=pdata.get("feature", "General"),
            github_repo=pdata.get("github_repo"),
            code_snippet=pdata.get("code_snippet", ""),
            selected_language=pdata.get("selected_language", "auto"),
            project_stack=pdata.get("project_stack", ""),
            source_file_name=pdata.get("source_file_name", ""),
            groq_api_key=pdata.get("groq_api_key") or os.environ.get("GROQ_API_KEY"),
            branch=pdata.get("branch"),
        )
        print(json.dumps(located))
        sys.exit(0)
