"""Install the built distribution as base and Notion-only consumers."""

from importlib.metadata import Distribution, distribution, requires
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import venv
import zipfile

from packaging.requirements import Requirement
from packaging.tags import parse_tag, sys_tags
from packaging.utils import canonicalize_name

# Base validation libraries and their dependencies; adapter libraries remain optional.
BASE_PACKAGES = {"pydantic", "pydantic-core", "pydantic_core", "annotated-types", "typing-extensions", "typing_extensions", "typing-inspection", "jsonschema", "jsonschema-specifications", "referencing", "rpds-py", "attrs"}

# httpx and what it pulls in.
NOTION_PACKAGES = {
    "httpx", "httpcore", "h11", "anyio", "idna", "certifi", "sniffio",
    "typing-extensions", "typing_extensions", "exceptiongroup",
}


def build_package_index(wheelhouse: Path) -> None:
    """Stand in for PyPI: repack the locked dependencies installed here as wheels."""
    wheelhouse.mkdir()
    pending = [(Requirement(line), {"notion"}) for line in requires("t6") or []]
    built: set[str] = set()
    while pending:
        requirement, extras = pending.pop()
        name = canonicalize_name(requirement.name)
        marker = requirement.marker
        if name in built or (marker and not any(marker.evaluate({"extra": extra}) for extra in extras | {""})):
            continue
        built.add(name)
        dependency = distribution(name)
        repack(dependency, wheelhouse)
        pending += [(Requirement(line), requirement.extras) for line in dependency.requires or []]


def repack(dependency: Distribution, wheelhouse: Path) -> None:
    supported = set(sys_tags())
    wheel_file = dependency.read_text("WHEEL") or ""
    tag = next(
        tag
        for line in wheel_file.splitlines()
        if line.startswith("Tag: ")
        for tag in parse_tag(line.removeprefix("Tag: "))
        if tag in supported
    )
    filename = f"{dependency.metadata['Name'].replace('-', '_')}-{dependency.version}-{tag}.whl"
    with zipfile.ZipFile(wheelhouse / filename, "w") as archive:
        for file in dependency.files or []:
            # Console scripts live outside site-packages; pip recreates them.
            if ".." not in file.parts and "__pycache__" not in file.parts:
                archive.write(str(file.locate()), file.as_posix())


class InstallationTests(unittest.TestCase):
    def test_base_and_notion_install_without_other_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(
                [sys.executable, "-m", "hatchling", "build", "-t", "wheel", "-d", str(root)],
                check=True,
                capture_output=True,
                text=True,
            )
            wheel = next(root.glob("*.whl"))
            wheelhouse = root / "index"
            build_package_index(wheelhouse)
            for extra in ("", "[notion]", "[client]"):
                with self.subTest(extra=extra):
                    environment = root / (extra.strip("[]") if extra else "base")
                    venv.create(environment, with_pip=True)
                    python = environment / "bin" / "python"
                    self.run_command(python, "-m", "pip", "install", "--no-index", "--find-links", str(wheelhouse), f"{wheel}{extra}")
                    self.run_command(python, "-c", "import t6.domain; import t6.lookup; import t6.drives, t6.drives.testing")
                    if not extra:
                        self.run_command(python, "-c", "import t6.integrations.transcribe; from t6.integrations.transcribe import render_srt")
                        self.run_command(python, "-c", """
try:
    import t6.integrations.transcribe.adapter
except ImportError as error:
    assert 't6[transcribe]' in str(error)
else:
    raise AssertionError('adapter unexpectedly imported without its extra')
""")
                    installed = json.loads(self.run_command(python, "-c", self.distribution_probe()))
                    # Adapter libraries sit behind their own extra only.
                    self.assertEqual(
                        set(installed["dependencies"]),
                        {
                            "httpx<1,>=0.27; extra == 'notion'",
                            "pydantic<3,>=2.7",
                            "jsonschema<5,>=4.23",
                            "referencing<1,>=0.35",
                            "pyyaml<7,>=6; extra == 'server'",
                            "cryptography<48,>=43; extra == 'server'",
                            "jsonschema<5,>=4.23; extra == 'server'",
                            "referencing<1,>=0.35; extra == 'server'",
                            "httpx<1,>=0.27; extra == 'transcribe'",
                            "elevenlabs<3,>=2.78.0; extra == 'transcribe'",
                            "psycopg[binary]<4,>=3.2; extra == 'resolve'",
                            "openpyxl<4,>=3.1; extra == 'drives'",
                            "pillow<13,>=11; extra == 'llm'",
                            "rapidfuzz<4,>=3.9; extra == 'lookup'",
                            "cryptography<48,>=43; extra == 'google'",
                            "pyyaml<7,>=6; extra == 'wheel'",
                        },
                    )
                    self.assertEqual(
                        set(installed["extras"]),
                        {"client", "notion", "privacy", "llm", "frameio", "resolve", "instagantt", "lookup", "drives", "server", "worker", "transcribe", "google", "wheel"},
                    )
                    # A fresh environment may include setuptools on Python 3.11.
                    allowed = {"t6", "pip", "setuptools"} | BASE_PACKAGES
                    if extra == "[client]":
                        self.run_command(python, "-c", "import sys; import t6.client; assert not any(x.startswith(('t6.apps.server', 't6.integrations.notion')) for x in sys.modules)")
                    if extra == "[notion]":
                        allowed |= NOTION_PACKAGES
                        self.run_command(python, "-c", "import t6.integrations.notion, t6.integrations.notion.testing")
                    self.assertLessEqual(set(installed["packages"]), allowed)
                    output = self.run_command(environment / "bin" / "t6", "version")
                    self.assertEqual(json.loads(output), {"version": "0.8.2"})

    @staticmethod
    def run_command(executable: Path, *arguments: str) -> str:
        return subprocess.run(
            [str(executable), *arguments], check=True, capture_output=True, text=True
        ).stdout

    @staticmethod
    def distribution_probe() -> str:
        return """
import json
from importlib.metadata import distributions, metadata, requires
print(json.dumps({
    "dependencies": requires("t6") or [],
    "extras": metadata("t6").get_all("Provides-Extra"),
    "packages": [distribution.metadata["Name"].lower() for distribution in distributions()],
}))
"""


if __name__ == "__main__":
    unittest.main()
