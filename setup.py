# The MIT License (MIT)
# Copyright © 2023 Yuma Rao
# Copyright © 2026 Tensorader

import os
import pathlib
import re
from setuptools import find_packages, setup

HERE = pathlib.Path(__file__).parent


def read_requirements(path: str) -> list[str]:
    lines = (HERE / path).read_text().splitlines()
    reqs: list[str] = []
    for req in lines:
        req = req.strip()
        if not req or req.startswith("#"):
            continue
        if req.startswith("git+") or "@" in req:
            match = re.search(r"(#egg=)([\w\-_]+)", req)
            if match:
                reqs.append(match.group(2))
            continue
        reqs.append(req)
    return reqs


init_text = (HERE / "Tensorader" / "__init__.py").read_text(encoding="utf-8")
version_match = re.search(r"^__version__ = ['\"]([^'\"]*)['\"]", init_text, re.M)
if not version_match:
    raise RuntimeError("Unable to find version in Tensorader/__init__.py")
version_string = version_match.group(1)

setup(
    name="Tensorader",
    version=version_string,
    description="Tensorader - AI powered Algo Trading",
    long_description=(HERE / "README.md").read_text(encoding="utf-8"),
    long_description_content_type="text/markdown",
    url="https://github.com/tensorader/tensorader",
    author="Captain",
    packages=find_packages(exclude=("tests", "tests.*", "neurons", "neurons.*")),
    include_package_data=True,
    license="MIT",
    python_requires=">=3.10",
    install_requires=read_requirements("requirements.txt"),
    classifiers=[
        "Development Status :: 3 - Alpha",
        "Intended Audience :: Developers",
        "License :: OSI Approved :: MIT License",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.10",
        "Topic :: Scientific/Engineering :: Artificial Intelligence",
    ],
)
