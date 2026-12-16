import json
import os
import sys
import time
from datetime import datetime
from urllib.parse import urlparse, urlunparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from bs4 import BeautifulSoup
import urllib3

# Disable SSL warnings (since we are using verify=False)
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ================= CONFIGURATION =================
API_URL = "https://clientdialer.callengine.org/api/dialers"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Referer": "https://clientdialer.callengine.org/",
}
MAX_WORKERS = 12
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 15
RETRY_TRIES = 2
RETRY_DELAY = 1
CACHE_FILE = os.path.join(
    os.path.dirname(sys.executable) if getattr(sys, 'frozen', False) else os.path.dirname(os.path.abspath(__file__)),
    "dialer_cache.json"
)
# =================================================


def save_cache(dialers):
    """Save dialer data to local JSON cache."""
    data = {"saved_at": datetime.now().isoformat(), "dialers": dialers}
    with open(CACHE_FILE, "w") as f:
        json.dump(data, f, indent=2)


def load_cache():
    """Load dialer data from local JSON cache, or return None on failure."""
    if not os.path.exists(CACHE_FILE):
        return None
    try:
        with open(CACHE_FILE, "r") as f:
            data = json.load(f)
        dialers = data.get("dialers", [])
        saved_at = data.get("saved_at", "unknown")
        print(f"[!] Loaded {len(dialers)} dialers from cache (saved: {saved_at}).")
        return dialers
    except (json.JSONDecodeError, IOError) as e:
        print(f"[-] Cache file corrupt or unreadable: {e}")
        return None


def validate_dialer_list(dialer_data):
    """Filter and validate dialer entries from raw API data."""
    if not isinstance(dialer_data, list):
        print(f"[-] API did not return a list. Got {type(dialer_data)}. Aborting.")
        return []
    required_keys = {"dialer_url", "admin_username", "admin_password"}
    valid_dialers = []
    for idx, dialer in enumerate(dialer_data):
        if not isinstance(dialer, dict):
            print(f"[-] Item {idx} is not a dictionary, skipping.")
            continue
        missing = required_keys - dialer.keys()
        if missing:
            print(f"[-] Dialer {idx} missing keys {missing}, skipping.")
            continue
        valid_dialers.append(dialer)
    return valid_dialers


def fetch_dialer_data():
    """Fetch and validate dialer configurations from API, with cache fallback."""
    try:
        print(f"Sending GET request to {API_URL}...")
        response = retry_request(requests.get, API_URL, headers=HEADERS, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
        response.raise_for_status()

        dialer_data = response.json()
        valid_dialers = validate_dialer_list(dialer_data)

        if valid_dialers:
            save_cache(valid_dialers)
            print(f"Success! Retrieved {len(valid_dialers)} valid dialer configurations out of {len(dialer_data)} total.")
        return valid_dialers

    except Exception as e:
        print(f"[-] API request failed: {e}")
        cached = load_cache()
        if cached:
            return cached
        print("[-] No cache available. Aborting.")
        return []


def build_validation_url(dialer_url: str) -> str:
    """Construct the correct valid8.php URL using proper port/scheme logic."""
    base = dialer_url.rstrip('/')
    parsed = urlparse(base)

    if "callengine.org" in parsed.netloc:
        current_port = parsed.port
        if current_port not in (446, 81):
            netloc = parsed.hostname + ":446"
            parsed = parsed._replace(scheme="https", netloc=netloc)

    validation_path = "/valid8.php"
    return urlunparse(parsed) + validation_path


def build_validation_candidates(dialer_url: str):
    """Build ordered candidate URLs for locating the validation form."""
    base = dialer_url.rstrip('/')
    parsed = urlparse(base)
    host = parsed.hostname
    scheme = parsed.scheme or "https"
    netloc = parsed.netloc
    path = parsed.path.rstrip('/')

    candidates = [build_validation_url(dialer_url)]

    def add(url):
        if url not in candidates:
            candidates.append(url)

    if host:
        if path:
            dirpath = path.rsplit('/', 1)[0]
            add(f"{scheme}://{netloc}{dirpath}/valid8.php")
            add(f"{scheme}://{netloc}/valid8.php")

        add(f"https://{host}:446/valid8.php")
        add(f"https://{host}:81/valid8.php")
        add(f"http://{host}:81/valid8.php")
        add(f"https://{host}/valid8.php")

        add(base + "/")
        add(f"https://{host}:446/")
        add(f"https://{host}:81/")
        add(f"http://{host}:81/")

    return candidates


def find_validation_form(session, candidates):
    """Probe candidate URLs for a login form; returns (url, form, error)."""
    primary_error = None

    for index, url in enumerate(candidates):
        try:
            get_response = retry_request(session.get, url, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
            get_response.raise_for_status()
        except requests.exceptions.Timeout:
            if index == 0:
                return None, None, "Connection timed out after retries (Server offline?)"
            continue
        except requests.exceptions.HTTPError as http_err:
            if index == 0:
                primary_error = f"HTTP Error {http_err.response.status_code}"
            continue
        except Exception as e:
            if index == 0:
                return None, None, f"Connection error: {e}"
            continue

        soup = BeautifulSoup(get_response.text, "html.parser")
        form = soup.find("form")
        if form:
            text_input = form.find("input", {"type": "text"})
            pass_input = form.find("input", {"type": "password"})
            if text_input and pass_input:
                return url, form, None
            if index == 0:
                primary_error = "Could not identify login fields."
        elif index == 0:
            primary_error = "No authentication form found."

    return None, None, primary_error or "No authentication form found."


def is_retryable(exception):
    """Check if an exception is worth retrying (transient) vs permanent."""
    err_str = str(exception).lower()
    if any(kw in err_str for kw in ("namesresolutionerror", "name or service not known", "getaddrinfo failed", "sslerror", "tlsv1")):
        return False
    return True


def retry_request(func, *args, **kwargs):
    """Simple retry decorator for network calls."""
    kwargs['verify'] = False
    last_exception = None
    for attempt in range(RETRY_TRIES + 1):
        try:
            return func(*args, **kwargs)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            last_exception = e
            if not is_retryable(e):
                raise
            if attempt < RETRY_TRIES:
                time.sleep(RETRY_DELAY)
                continue
            raise
    raise last_exception


def validate_ip_on_server(dialer_url, username, password, name):
    candidates = build_validation_candidates(dialer_url)

    with requests.Session() as session:
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        })
        session.verify = False  # Disable SSL verification for this session

        try:
            validation_url, form, error = find_validation_form(session, candidates)
            if error:
                return f"[-] {name}: {error}"

            text_input = form.find("input", {"type": "text"})
            pass_input = form.find("input", {"type": "password"})
            user_field_name = text_input.get("name")
            pass_field_name = pass_input.get("name")

            payload = {
                user_field_name: username,
                pass_field_name: password,
                "submit": "Submit",
            }

            post_response = retry_request(session.post, validation_url, data=payload, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))

            body = post_response.text
            body_lower = body.lower()

            if "Login Validated" in body or "Redirecting" in body:
                return f"[+] {name}: Successfully whitelisted!"

            if any(marker in body_lower for marker in ("login incorrect", "account is inactive", "incorrect", "invalid credentials", "access denied", "too many attempts")):
                return f"[-] {name}: Login rejected (check API credentials)."

            if any(marker in body_lower for marker in ("successfully whitelisted", "successfully approved", "successfully validated", "has been whitelisted", "ip whitelisted", "whitelist successful", "has been approved", "ip approved", "access granted")):
                return f"[+] {name}: Successfully whitelisted!"

            return f"[-] {name}: Validation failed or response changed."

        except requests.exceptions.Timeout:
            return f"[-] {name}: Connection timed out after retries (Server offline?)"
        except requests.exceptions.HTTPError as http_err:
            return f"[-] {name}: HTTP Error {http_err.response.status_code}"
        except Exception as e:
            return f"[-] {name}: Connection error: {e}"


def main():
    dialers = fetch_dialer_data()
    if not dialers:
        print("[-] No valid dialer data collected. Exiting.")
        return

    print(f"[*] Starting parallel IP validation across {len(dialers)} hosts using {MAX_WORKERS} threads...\n")

    success_count = 0
    fail_count = 0

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {}
        for dialer in dialers:
            url = dialer.get("dialer_url")
            user = dialer.get("admin_username")
            pwd = dialer.get("admin_password")
            name = dialer.get("name", "Unknown Dialer")
            future = executor.submit(validate_ip_on_server, url, user, pwd, name)
            futures[future] = name

        total = len(futures)
        for future in as_completed(futures):
            result_message = future.result()
            progress = success_count + fail_count + 1
            print(f"[{progress}/{total}] {result_message}")
            if "[+]" in result_message:
                success_count += 1
            else:
                fail_count += 1

    print(f"\n[+] Validation loop complete. Success: {success_count} | Failed/Skipped: {fail_count}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[-] Process interrupted by user.")
    finally:
        input("\nPress Enter to exit...")