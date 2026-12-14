"""Phase 5 M9: multi-module Maven and Gradle builds, really run on the host. Uses the wrappers and
cached dependencies of bench/java-templates (gitignored; skipped when absent)."""

import shutil
from pathlib import Path

import pytest

from worker import detect
from worker.policy import run_command

TPL = Path(__file__).resolve().parents[2] / "bench" / "java-templates"
PARENT = """<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>
  <parent><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-parent</artifactId>
    <version>4.2.0</version></parent>
  <groupId>com.example</groupId><artifactId>multi</artifactId><version>1</version><packaging>pom</packaging>
  <properties><java.version>21</java.version></properties>
  <modules><module>core</module><module>app</module></modules></project>"""
CHILD = """<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>
  <parent><groupId>com.example</groupId><artifactId>multi</artifactId><version>1</version></parent>
  <artifactId>{name}</artifactId><dependencies>{dep}
    <dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-webmvc-test</artifactId>
      <scope>test</scope></dependency></dependencies></project>"""
CORE_DEP = "<dependency><groupId>com.example</groupId><artifactId>core</artifactId><version>1</version></dependency>"
GRADLE = """plugins {{ id 'java'; id 'org.springframework.boot' version '4.2.0' apply false
  id 'io.spring.dependency-management' version '1.1.7' }}
subprojects {{ apply plugin: 'java'; apply plugin: 'io.spring.dependency-management'
  repositories {{ mavenCentral() }}
  dependencyManagement {{ imports {{ mavenBom 'org.springframework.boot:spring-boot-dependencies:4.2.0' }} }}
  dependencies {{ testImplementation 'org.springframework.boot:spring-boot-starter-webmvc-test'
    testRuntimeOnly 'org.junit.platform:junit-platform-launcher' }}
  tasks.named('test') {{ useJUnitPlatform() }} }}
project(':app') {{ dependencies {{ implementation project(':core') }} }}
"""


def java(root, module, name, body):
    for kind, cls, text in [("main", name, f"public class {name} {{ {body} }}"),
                            ("test", f"{name}Test", f"class {name}Test {{ @org.junit.jupiter.api.Test void works() {{ "
                                                    f"org.junit.jupiter.api.Assertions.assertEquals(2, {name}.two()); }} }}")]:
        p = root / module / "src" / kind / "java" / "com" / "example" / f"{cls}.java"
        p.parent.mkdir(parents=True)
        p.write_text(f"package com.example;\n{text}\n")


@pytest.mark.parametrize("build", ["maven", "gradle"])
def test_multi_module_build_runs_whole_and_one_module(tmp_path, build):
    if not (TPL / build).is_dir():
        pytest.skip(f"no {build} template")
    root = tmp_path / "multi"
    root.mkdir()
    for f in (["mvnw", "mvnw.cmd", ".mvn"] if build == "maven" else ["gradlew", "gradlew.bat", "gradle"]):
        src = TPL / build / f
        shutil.copytree(src, root / f) if src.is_dir() else shutil.copy(src, root / f)
    java(root, "core", "Core", "public static int two() { return 2; }")
    java(root, "app", "App", "public static int two() { return Core.two(); }")
    if build == "maven":
        (root / "pom.xml").write_text(PARENT)
        (root / "core/pom.xml").write_text(CHILD.format(name="core", dep=""))
        (root / "app/pom.xml").write_text(CHILD.format(name="app", dep=CORE_DEP))
    else:
        (root / "settings.gradle").write_text("rootProject.name = 'multi'\ninclude 'core', 'app'\n")
        (root / "build.gradle").write_text(GRADLE.replace("{{", "{").replace("}}", "}"))
    assert detect.modules(root) == ["core", "app"]

    def run(n, **kw):
        r = run_command(root, f"{build} test", [], [], run_dir=tmp_path / f"run{n}", **kw)
        assert r["exit_code"] == 0, r["stdout"][-1500:] + r["stderr"][-1500:]
        return r["tests"]["total"]

    assert run(1) == 2
    assert run(2, module="core") == 1
    assert run(3, module="app", select="AppTest") == 1
