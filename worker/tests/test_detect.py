"""Phase 5 M7: detection, select/module, framework hints, uncovered."""

import sys

import pytest

from worker import agent, detect, policy
from worker.policy import PolicyError, run_command
from worker.tests.test_tasks import FakeClient, call, contract, mgr, reply, repo  # noqa: F401 (fixture)


def w(root, rel, text=""):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


POM = """<?xml version="1.0"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <parent><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-parent</artifactId>
    <version>4.2.0</version></parent>
  <properties><java.version>21</java.version></properties>
  {modules}
  <dependencies>
    <dependency><artifactId>spring-boot-starter-webmvc</artifactId></dependency>
    <dependency><artifactId>spring-boot-starter-webmvc-test</artifactId><scope>test</scope></dependency>
  </dependencies>
</project>"""
MODULE = """<project xmlns="http://maven.apache.org/POM/4.0.0">{modules}
  <dependencies><dependency><artifactId>testcontainers-postgresql</artifactId><scope>test</scope></dependency>
  </dependencies></project>"""


def test_single_module_maven_spring(tmp_path):
    w(tmp_path, "pom.xml", POM.format(modules=""))
    w(tmp_path, "mvnw.cmd")
    w(tmp_path, "src/test/resources/application-test.yml", "spring.datasource.password: hunter2")
    d = detect.inspect(tmp_path)
    j = d["java"]
    assert (j["build"], j["spring_boot"], j["java_version"], j["modules"]) == ("maven", "4.2.0", "21", [])
    assert j["test_libs"] == ["spring-boot-starter-webmvc-test"] and j["wrapper"] == ["mvnw.cmd"]
    assert j["test_profiles"] == ["application-test.yml"] and "hunter2" not in str(d)  # names, never contents
    assert d["stacks"] == ["java", "spring"] and d["commands"]["detected"] == ["maven test"]


def test_multi_module_maven_nested(tmp_path):
    w(tmp_path, "pom.xml", POM.format(modules="<modules><module>core</module><module>api</module></modules>"))
    w(tmp_path, "core/pom.xml", MODULE.format(modules="<modules><module>util</module></modules>"))
    w(tmp_path, "core/util/pom.xml", MODULE.format(modules=""))
    w(tmp_path, "api/pom.xml", "<project><broken")
    j = detect.inspect(tmp_path)["java"]
    assert j["modules"] == ["core", "core/util", "api"]
    assert "testcontainers-postgresql" in j["test_libs"] and j["errors"] and "api/pom.xml" in j["errors"][0]


def test_gradle_kts_multi_module(tmp_path):
    w(tmp_path, "settings.gradle.kts", 'rootProject.name = "x"\ninclude("app", ":libs:util")\n')
    w(tmp_path, "build.gradle.kts", 'plugins { id("org.springframework.boot") version "3.5.4" }\n'
                                    "java { toolchain { languageVersion = JavaLanguageVersion.of(17) } }\n"
                                    'dependencies { testImplementation("org.springframework.boot:spring-boot-starter-test") }')
    w(tmp_path, "libs/util/build.gradle.kts", 'dependencies { testImplementation("org.testcontainers:junit-jupiter:1.20") }')
    w(tmp_path, "gradlew.bat")
    j = detect.inspect(tmp_path)["java"]
    assert (j["build"], j["spring_boot"], j["java_version"]) == ("gradle", "3.5.4", "17")
    assert j["modules"] == ["app", "libs:util"]
    assert j["test_libs"] == ["junit-jupiter", "spring-boot-starter-test"]


def test_gradle_groovy(tmp_path):
    w(tmp_path, "settings.gradle", "include 'web', 'domain'\n")
    w(tmp_path, "build.gradle", "plugins { id 'org.springframework.boot' version '4.2.0' }\nsourceCompatibility = '21'\n")
    j = detect.inspect(tmp_path)["java"]
    assert (j["spring_boot"], j["java_version"], j["modules"]) == ("4.2.0", "21", ["web", "domain"])


COMPOSER = '{"require": {"php": "^8.3", "laravel/framework": "^12.0"}, "require-dev": {%s}}'
COMPOSE = """services:
  laravel.test:
    build: ./vendor/laravel/sail/runtimes/8.4
    image: sail-8.4/app
    environment:
      DB_PASSWORD: '${DB_PASSWORD}'
  pgsql:
    image: 'postgres:17'
volumes:
  sail-pgsql: {}
"""


def test_laravel_pest_sail_and_compose(tmp_path):
    w(tmp_path, "artisan")
    w(tmp_path, "composer.json", COMPOSER % '"pestphp/pest": "^3", "laravel/sail": "^1"')
    w(tmp_path, "composer.lock", '{"packages": [{"name": "laravel/framework", "version": "v12.4.1"}]}')
    w(tmp_path, "phpunit.xml", '<phpunit><php><env name="DB_CONNECTION" value="sqlite"/>'
                               '<env name="DB_PASSWORD" value="secret"/></php></phpunit>')
    w(tmp_path, "docker-compose.yml", COMPOSE)
    w(tmp_path, ".env", "DB_PASSWORD=real")
    d = detect.inspect(tmp_path)
    lv = d["laravel"]
    assert (lv["php"], lv["laravel"], lv["tests"], lv["sail"]) == ("^8.3", "v12.4.1", "pest", True)
    assert lv["phpunit_db"] == {"DB_CONNECTION": "sqlite"}
    assert d["compose_files"] == [{"file": "docker-compose.yml",
                                   "services": {"laravel.test": "sail-8.4/app", "pgsql": "postgres:17"}}]
    assert "secret" not in str(d) and "real" not in str(d) and "laravel" in d["stacks"]


def test_laravel_phpunit(tmp_path):
    w(tmp_path, "artisan")
    w(tmp_path, "composer.json", COMPOSER % '"phpunit/phpunit": "^11"')
    lv = detect.inspect(tmp_path)["laravel"]
    assert (lv["tests"], lv["sail"], lv["laravel"]) == ("phpunit", False, "^12.0")


# ---------- select / module ----------

@pytest.mark.parametrize("name, select, expected", [
    ("maven test", "FooTest,BarTest#baz", ["-Dtest=FooTest,BarTest#baz", "-Dsurefire.failIfNoSpecifiedTests=false"]),
    ("gradle test", "FooTest,BarTest#baz", ["--tests", "FooTest", "--tests", "BarTest.baz"]),
    ("pytest", "test_a,test_b", ["-k", "test_a or test_b"]),
    ("cargo test", "parse", ["--", "parse"]),
    ("pest", "creates,deletes", ["--filter", "creates|deletes"]),
])
def test_select_maps_to_each_runner(tmp_path, name, select, expected):
    assert policy._selection(name, tmp_path, select, None) == ({}, expected)


@pytest.mark.parametrize("name, select, module, msg", [
    ("maven test", "Foo Test", None, "only letters"),
    ("maven test", "Foo;rm", None, "only letters"),
    ("maven test", "-Dx=1", None, "only letters"),
    ("npm test", "x", None, "does not take select"),
    ("pytest", None, "core", "does not take a module"),
    ("maven test", None, "nope", "unknown module"),
    ("maven test", None, "../x", "unknown module"),
])
def test_bad_select_or_module_refused(tmp_path, name, select, module, msg):
    w(tmp_path, "pom.xml", POM.format(modules="<modules><module>core</module></modules>"))
    with pytest.raises(PolicyError, match=msg):
        policy._selection(name, tmp_path, select, module)


def test_module_maps_to_maven_and_gradle(tmp_path):
    w(tmp_path, "pom.xml", POM.format(modules="<modules><module>core</module></modules>"))
    assert policy._selection("maven test", tmp_path, "X", "core")[1][:3] == ["-pl", "core", "-am"]
    g = tmp_path / "g"
    w(g, "settings.gradle", "include 'libs:util'")
    w(g, "build.gradle")
    assert policy._selection("gradle test", g, None, "libs:util") == ({"test": ":libs:util:test"}, [])


def test_select_really_filters_a_pytest_run(tmp_path):
    w(tmp_path, "tests/test_x.py", "def test_one(): pass\ndef test_two(): pass\n")
    r = run_command(tmp_path, "pytest", [], [], select="test_one", run_dir=tmp_path.parent / "run")
    assert r["exit_code"] == 0 and r["tests"]["passed"] == 1 and r["select"] == "test_one"


# ---------- prompt hints and uncovered ----------

def test_spring_hints_follow_the_boot_version(tmp_path):
    w(tmp_path, "pom.xml", POM.format(modules=""))
    h = agent.framework_hints(tmp_path)
    assert "Spring Boot 4.2.0" in h and "org.springframework.boot.webmvc.test.autoconfigure.WebMvcTest" in h
    w(tmp_path, "pom.xml", POM.format(modules="").replace("4.2.0", "3.5.4"))
    assert "org.springframework.boot.test.autoconfigure.web.servlet.WebMvcTest" in agent.framework_hints(tmp_path)
    assert agent.framework_hints(tmp_path / "missing") == ""
    assert len(h.splitlines()) <= 16  # stays small: the model's context is 32K


def test_laravel_hints(tmp_path):
    w(tmp_path, "artisan")
    w(tmp_path, "composer.json", COMPOSER % '"pestphp/pest": "^3"')
    h = agent.framework_hints(tmp_path)
    assert "Laravel ^12.0" in h and "uses(RefreshDatabase::class)" in h and "Http::fake()" in h


def test_hints_reach_the_model_and_uncovered_reaches_the_report(tmp_path, repo):
    w(repo, "pom.xml", POM.format(modules=""))
    from worker.tests.test_tasks import git
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "pom")
    seen = {}

    def first():
        return reply(call("run_tests", command="pytest", select="test_x"))

    def last():
        return reply(call("finish", summary="done", uncovered=["leap years"]))

    fc = FakeClient(first, last)
    orig = fc.chat
    fc.chat = lambda **kw: seen.setdefault("system", kw["messages"][0]["content"]) and orig(**kw)
    m = mgr(tmp_path, fc)
    m.submit(contract(repo, verification={"required": []}))
    m.wait(10)
    r = m.result("T-1")
    assert "Spring Boot 4.2.0" in seen["system"]
    assert r["report"]["uncovered"] == ["leap years"]
    assert r["test_runs"][0]["select"] == "test_x"  # Claude can tell a filtered run from a full one
