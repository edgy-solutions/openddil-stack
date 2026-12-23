"""
Guard for docker-compose.yml: services that read the database's tables must
wait for the schema step (atlas-init) to end well.

No container, no port, no YAML dependency: the tests read the compose file
with a small reader that handles the subset this file uses (nested mappings,
block and inline lists, quoted scalars, folded `>` scalars, comments).
"""
import re
from pathlib import Path

COMPOSE = Path(__file__).resolve().parent.parent / "docker-compose.yml"
SCHEMA_STEP = "atlas-init"
DB = "postgres"


# --------------------------------------------------------------------------
# Reader
# --------------------------------------------------------------------------
def _strip_comment(text):
    quote = None
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or text[i - 1] in " \t"):
            return text[:i].rstrip()
    return text.rstrip()


def _scalar(text):
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _split_inline(body):
    items, cur, quote = [], "", None
    for ch in body:
        if quote:
            cur += ch
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            cur += ch
        elif ch == ",":
            items.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        items.append(cur)
    return [_scalar(x) for x in items]


def _value(text):
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        return _split_inline(text[1:-1])
    return _scalar(text)


def parse_yaml(source):
    """Parse the compose subset into dicts, lists and strings."""
    lines = []  # (indent, raw)
    for raw in source.splitlines():
        if raw.strip():
            lines.append((len(raw) - len(raw.lstrip(" ")), raw))
    pos = 0

    def block(indent):
        nonlocal pos
        if pos >= len(lines):
            return None
        stripped = _strip_comment(lines[pos][1].strip())
        if stripped.startswith("- ") or stripped == "-":
            return seq(indent)
        return mapping(indent)

    def next_code():
        # skip comment-only lines
        nonlocal pos
        while pos < len(lines) and _strip_comment(lines[pos][1].strip()) == "":
            pos += 1

    def seq(indent):
        nonlocal pos
        out = []
        while True:
            next_code()
            if pos >= len(lines) or lines[pos][0] != indent:
                return out
            text = _strip_comment(lines[pos][1].strip())
            if not text.startswith("-"):
                return out
            out.append(_value(text[1:].strip()))
            pos += 1

    def mapping(indent):
        nonlocal pos
        out = {}
        while True:
            next_code()
            if pos >= len(lines) or lines[pos][0] != indent:
                return out
            text = _strip_comment(lines[pos][1].strip())
            key, sep, rest = text.partition(":")
            if not sep:
                return out
            key = _scalar(key)
            rest = rest.strip()
            pos += 1
            if rest in (">", "|", ">-", "|-"):
                parts = []
                while pos < len(lines) and lines[pos][0] > indent:
                    parts.append(lines[pos][1].strip())
                    pos += 1
                out[key] = " ".join(parts)
            elif rest:
                out[key] = _value(rest)
            else:
                next_code()
                if pos < len(lines) and (
                    lines[pos][0] > indent
                    or (
                        lines[pos][0] == indent
                        and _strip_comment(lines[pos][1].strip()).startswith("-")
                    )
                ):
                    out[key] = block(lines[pos][0])
                else:
                    out[key] = None

    return mapping(0)


# --------------------------------------------------------------------------
# Facts read from a parsed compose file
# --------------------------------------------------------------------------
def depends_on(service):
    """Return {name: condition}; the list form means service_started."""
    dep = service.get("depends_on")
    if not dep:
        return {}
    if isinstance(dep, list):
        return {name: "service_started" for name in dep}
    return {name: (cfg or {}).get("condition", "service_started") for name, cfg in dep.items()}


def environment(service):
    env = service.get("environment")
    if not env:
        return {}
    if isinstance(env, list):
        out = {}
        for item in env:
            k, _, v = item.partition("=")
            out[k] = v
        return out
    return {k: ("" if v is None else v) for k, v in env.items()}


def command_words(service):
    cmd = service.get("command")
    if cmd is None:
        return []
    return cmd if isinstance(cmd, list) else cmd.split()


def names_database(service, db=DB):
    """True when an environment value or a command argument names the db host.

    This is the only way the tests find a service that needs the tables. A
    service that reaches the database by another route (a network alias, a
    host name put together from another variable, an address kept in a file)
    is not found, and nothing here lists the services that ought to be found.
    A new service of that kind needs its own line in these tests.
    """
    pattern = re.compile(r"(?<![\w.-])" + re.escape(db) + r"(?![\w-])")
    texts = list(environment(service).values()) + [str(w) for w in command_words(service)]
    return any(pattern.search(t) for t in texts)


def database_clients(services):
    return sorted(
        n for n, s in services.items() if n not in (DB, SCHEMA_STEP) and names_database(s)
    )


def load_services():
    return parse_yaml(COMPOSE.read_text())["services"]


# --------------------------------------------------------------------------
# Checks on the real file
# --------------------------------------------------------------------------
def test_schema_step_exists_and_does_not_restart():
    services = load_services()
    assert SCHEMA_STEP in services
    assert services[SCHEMA_STEP].get("restart") == "no"


def test_every_database_client_waits_for_schema_step_to_complete():
    services = load_services()
    clients = database_clients(services)
    assert clients, "no service is given the database's address; the rule found nothing"
    for name in clients:
        cond = depends_on(services[name]).get(SCHEMA_STEP)
        assert cond == "service_completed_successfully", (
            f"{name} is given the database's address but its wait for "
            f"{SCHEMA_STEP} is {cond!r}"
        )


def test_schema_step_waits_for_healthy_database():
    services = load_services()
    assert depends_on(services[SCHEMA_STEP]).get(DB) == "service_healthy"


def test_no_service_waits_for_schema_step_with_weaker_condition():
    for name, svc in load_services().items():
        cond = depends_on(svc).get(SCHEMA_STEP)
        assert cond in (None, "service_completed_successfully"), (name, cond)


# --------------------------------------------------------------------------
# Checks on the reader, on short inline samples
# --------------------------------------------------------------------------
SAMPLE = """\
services:
  db:
    image: x
  step:
    command: >
      apply
        --url "postgres://u:p@postgres:5432/d"
    depends_on:
      postgres:
        condition: service_healthy   # comment
    restart: "no"
  app:
    environment:
      DATABASE_URL: "postgresql://u:p@postgres:5432/d"
      OTHER: x
    depends_on:
      postgres:
        condition: service_healthy
      step:
        condition: service_completed_successfully
  listy:
    environment:
      - DATABASE_URL=postgres://postgres/d
    depends_on:
      - postgres
      - step
  cmdlist:
    command:
      - run
      - "--db=postgres:5432"
  other:
    environment:
      A: "redpanda:9092"
"""


def test_reader_mapping_form_and_folded_command():
    s = parse_yaml(SAMPLE)["services"]
    assert s["step"]["restart"] == "no"
    assert depends_on(s["step"]) == {"postgres": "service_healthy"}
    assert names_database(s["step"])
    assert depends_on(s["app"])["step"] == "service_completed_successfully"


def test_reader_list_form_depends_on_means_started():
    s = parse_yaml(SAMPLE)["services"]
    assert depends_on(s["listy"]) == {"postgres": "service_started", "step": "service_started"}


def test_reader_environment_list_form_and_command_list():
    s = parse_yaml(SAMPLE)["services"]
    assert environment(s["listy"]) == {"DATABASE_URL": "postgres://postgres/d"}
    assert names_database(s["listy"])
    assert names_database(s["cmdlist"])
    assert not names_database(s["other"])
    assert not names_database(s["db"])


def test_reader_rule_finds_clients_and_list_form_fails_the_check():
    s = parse_yaml(SAMPLE)["services"]
    clients = database_clients({k: v for k, v in s.items() if k != "step"})
    assert clients == ["app", "cmdlist", "listy"]
    ok = [c for c in clients if depends_on(s[c]).get("step") == "service_completed_successfully"]
    assert ok == ["app"]  # the list form ("started") does not pass
