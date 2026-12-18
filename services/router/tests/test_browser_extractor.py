import os
import sys
import unittest
from unittest.mock import patch, MagicMock

# Add src to python path for imports
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

import yaml

from browser_extractor import (
    clean_web_scraping_artifacts,
    validate_file_path,
    validate_commands,
    extract_and_validate_code,
    check_syntax_sanity,
    fix_yaml_list_indentation,
)


class TestBrowserExtractor(unittest.TestCase):

    def test_clean_web_scraping_artifacts(self):
        messy_html = """
        <div class="message-content">
            <button class="copy-btn">Copy code</button>
            <p>Here is the updated file:</p>
            <pre><code class="language-python">
# path/to/script.py
print("Hello ZeroGravity")
            </code></pre>
            <div class="action-buttons">
                <button>Edit prompt</button>
                <span>Share & export</span>
            </div>
        </div>
        """
        cleaned = clean_web_scraping_artifacts(messy_html)
        self.assertNotIn("Copy code", cleaned)
        self.assertNotIn("Edit prompt", cleaned)
        self.assertNotIn("<button>", cleaned)
        self.assertIn("print(\"Hello ZeroGravity\")", cleaned)

    def test_path_traversal_prevention(self):
        # Path traversal with ../
        valid, msg = validate_file_path("../../etc/passwd", workspace_root="/workspace")
        self.assertFalse(valid)
        self.assertIn("Path traversal attack detected", msg)

        # Path traversal embedded in path
        valid, msg = validate_file_path("src/../../secret.txt", workspace_root="/workspace")
        self.assertFalse(valid)
        self.assertIn("Path traversal attack detected", msg)

        # Absolute path outside workspace
        valid, msg = validate_file_path("C:/Windows/System32/cmd.exe", workspace_root="/workspace")
        self.assertFalse(valid)

        # Valid relative paths
        valid, msg = validate_file_path("services/router/src/app.py", workspace_root="/workspace")
        self.assertTrue(valid)

        valid, msg = validate_file_path("README.md", workspace_root="/workspace")
        self.assertTrue(valid)

    def test_command_safety_validation(self):
        # Dangerous commands
        valid, msg = validate_commands(["rm -rf /", "ls -la"])
        self.assertFalse(valid)
        self.assertIn("Dangerous command blocked", msg)

        valid, msg = validate_commands(["mkfs.ext4 /dev/sda1"])
        self.assertFalse(valid)

        # Safe commands
        valid, msg = validate_commands(["npm test", "python -m unittest discover"])
        self.assertTrue(valid)

    @patch("browser_extractor.LOCAL_AI_ENABLED", True)
    @patch("browser_extractor.httpx.post")
    def test_extract_and_validate_code_with_ollama_mock(self, mock_post):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "response": "print('hello from ollama')"
        }
        mock_post.return_value = mock_response

        raw_output = "<button>Copy code</button><pre><code class=\"language-python\"># src/main.py\nprint('raw code')</code></pre>"
        result = extract_and_validate_code(raw_output)

        self.assertTrue(result.get("valid"))
        self.assertEqual(len(result.get("files_to_write", [])), 1)
        self.assertEqual(result["files_to_write"][0]["path"], "src/main.py")
        self.assertEqual(result["files_to_write"][0]["content"], "print('hello from ollama')")

    @patch("browser_extractor.LOCAL_AI_ENABLED", False)
    @patch("browser_extractor.httpx.post")
    def test_extract_and_validate_code_local_ai_disabled(self, mock_post):
        raw_output = "<button>Copy code</button><pre><code class=\"language-python\"># src/main.py\nprint('raw code')</code></pre>"
        result = extract_and_validate_code(raw_output)

        mock_post.assert_not_called()
        self.assertTrue(result.get("valid"))
        self.assertEqual(len(result.get("files_to_write", [])), 1)
        self.assertEqual(result["files_to_write"][0]["path"], "src/main.py")
        self.assertIn("print('raw code')", result["files_to_write"][0]["content"])

    def test_extract_and_validate_code_path_traversal_rejected(self):
        raw_output = """
        ```python # ../../etc/shadow
        hacked
        ```
        """
        result = extract_and_validate_code(raw_output)
        self.assertFalse(result.get("valid"))
        self.assertIn("Path traversal attack detected", result.get("validation_notes", ""))

    def test_gemini_formatting_variants(self):
        # Variant A: Bold header before code block
        raw_output_a = """
        Here is the Fibonacci script:
        **main.py**
        ```python
        def fibonacci(n):
            return n if n <= 1 else fibonacci(n-1) + fibonacci(n-2)
        print("Hello from ZeroGravity!")
        ```
        """
        res_a = extract_and_validate_code(raw_output_a)
        self.assertTrue(res_a.get("valid"))
        self.assertEqual(len(res_a.get("files_to_write", [])), 1)
        self.assertEqual(res_a["files_to_write"][0]["path"], "main.py")

        # Variant B: Comment on first line inside code block
        raw_output_b = """
        ```python
        # src/auth.py
        import hashlib
        def hash_pw(pw):
            return hashlib.sha256(pw.encode()).hexdigest()
        ```
        """
        res_b = extract_and_validate_code(raw_output_b)
        self.assertTrue(res_b.get("valid"))
        self.assertEqual(res_b["files_to_write"][0]["path"], "src/auth.py")

        # Variant C: Prompt hint fallback
        raw_output_c = """
        ```python
        print("Calculated numbers")
        ```
        """
        res_c = extract_and_validate_code(raw_output_c, user_prompt="Create calc.py that prints numbers")
        self.assertTrue(res_c.get("valid"))
        self.assertEqual(res_c["files_to_write"][0]["path"], "calc.py")

        # Variant D: Multi-file extraction from Gemini Web DOM (File: <path> headers)
        raw_output_d = """
File: requirements.txt
Plaintext
fastapi
uvicorn
pytest

File: src/database.py
Python
import sqlite3
def get_db(): pass

File: tests/test_api.py
Python
def test_ok(): assert True

Bash
pip install -r requirements.txt
pytest tests/test_api.py
"""
        res_d = extract_and_validate_code(raw_output_d)
        self.assertTrue(res_d.get("valid"))
        self.assertEqual(len(res_d.get("files_to_write", [])), 3)
        paths = [f["path"] for f in res_d["files_to_write"]]
        self.assertEqual(paths, ["requirements.txt", "src/database.py", "tests/test_api.py"])
        self.assertIn("fastapi", res_d["files_to_write"][0]["content"])
        self.assertNotIn("Plaintext", res_d["files_to_write"][0]["content"])
        self.assertIn("pytest tests/test_api.py", res_d.get("commands_to_run", []))

    def test_typescript_nodejs_extraction(self):
        raw_ts = """
File: package.json
JSON
{
  "name": "zero-gravity-app",
  "version": "1.0.0",
  "scripts": {
    "test": "jest"
  }
}

File: tsconfig.json
JSON
{
  "compilerOptions": {
    "target": "ES2022",
    "module": "NodeNext"
  }
}

File: src/index.ts
TypeScript
import express, { Request, Response } from 'express';

const app = express();
app.get('/health', (req: Request, res: Response) => {
    res.json({ status: 'ok' });
});

export default app;

Bash
npm install
npm test
"""
        res = extract_and_validate_code(raw_ts)
        self.assertTrue(res.get("valid"))
        self.assertEqual(len(res.get("files_to_write", [])), 3)
        paths = [f["path"] for f in res["files_to_write"]]
        self.assertEqual(paths, ["package.json", "tsconfig.json", "src/index.ts"])
        self.assertIn("zero-gravity-app", res["files_to_write"][0]["content"])
        self.assertIn("npm test", res.get("commands_to_run", []))

    def test_java_spring_boot_extraction_and_package_mapping(self):
        raw_java = """
File: pom.xml
XML
<project xmlns="http://maven.apache.org/POM/4.0.0">
    <modelVersion>4.0.0</modelVersion>
    <groupId>com.example</groupId>
    <artifactId>demo</artifactId>
    <version>0.0.1-SNAPSHOT</version>
</project>

File: src/main/resources/application.yaml
YAML
server:
  port: 8080
spring:
  application:
    name: demo-service

File: UserController.java
Java
package com.example.demo.controller;

import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
public class UserController {
    @GetMapping("/users")
    public String getUsers() {
        return "all users";
    }
}

File: UserControllerTest.java
Java
package com.example.demo.controller;

import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.assertTrue;

public class UserControllerTest {
    @Test
    void testSample() {
        assertTrue(true);
    }
}

Bash
mvn clean test
"""
        res = extract_and_validate_code(raw_java)
        self.assertTrue(res.get("valid"))
        self.assertEqual(len(res.get("files_to_write", [])), 4)
        paths = [f["path"] for f in res["files_to_write"]]
        self.assertIn("pom.xml", paths)
        self.assertIn("src/main/resources/application.yaml", paths)
        self.assertIn("src/main/java/com/example/demo/controller/UserController.java", paths)
        self.assertIn("src/test/java/com/example/demo/controller/UserControllerTest.java", paths)
        self.assertIn("mvn clean test", res.get("commands_to_run", []))

    def test_gradle_spring_boot_package_resolution(self):
        raw_gradle = """
File: build.gradle
```groovy
plugins {
    id 'java'
    id 'org.springframework.boot' version '3.2.0'
}
```

File: TaskController.java
```java
package com.example.taskmanager.controller;

import org.springframework.web.bind.annotation.RestController;

@RestController
public class TaskController {}
```

File: TaskRepository.java
```java
package com.example.taskmanager.repository;

public interface TaskRepository {}
```

File: TaskControllerTest.java
```java
package com.example.taskmanager.controller;

import org.junit.jupiter.api.Test;

public class TaskControllerTest {
    @Test
    void testList() {}
}
```
"""
        res = extract_and_validate_code(raw_gradle)
        self.assertTrue(res.get("valid"))
        files_map = {f["path"]: f["content"] for f in res["files_to_write"]}
        paths = list(files_map.keys())
        self.assertIn("build.gradle", paths)
        self.assertIn("plugins {", files_map["build.gradle"])
        self.assertIn("id 'org.springframework.boot' version '3.2.0'", files_map["build.gradle"])
        self.assertIn("src/main/java/com/example/taskmanager/controller/TaskController.java", paths)
        self.assertIn("src/main/java/com/example/taskmanager/repository/TaskRepository.java", paths)
        self.assertIn("src/test/java/com/example/taskmanager/controller/TaskControllerTest.java", paths)

    def test_yaml_json_syntax_validation(self):
        # Valid YAML
        valid, msg = check_syntax_sanity("application.yaml", "server:\n  port: 8080\n")
        self.assertTrue(valid)

        # Invalid YAML
        valid, msg = check_syntax_sanity("application.yaml", "server: [invalid yaml {")
        self.assertFalse(valid)
        self.assertIn("YAML SyntaxError", msg)

        # Valid JSON
        valid, msg = check_syntax_sanity("package.json", '{"name": "test"}')
        self.assertTrue(valid)

        # Invalid JSON
        valid, msg = check_syntax_sanity("package.json", '{"name": "test",,}')
        self.assertFalse(valid)
        self.assertIn("JSON SyntaxError", msg)

    def test_polyglot_command_safety(self):
        safe_cmds = [
            "npm install",
            "npm run build",
            "npm test",
            "mvn clean install",
            "./mvnw test",
            "gradle test",
            "./gradlew build",
            "pytest tests/",
            "python main.py",
        ]
        valid, msg = validate_commands(safe_cmds)
        self.assertTrue(valid)

    def test_multi_turn_javascript_fibonacci_extraction(self):
        # Turn 1: package.json + Two JS files (fibonacci.js with `< 0` and cli.js with `> 0`)
        turn1_raw = """
Certainly! Here is the modular Fibonacci project:

File: package.json
```json
{
  "name": "modular-fibonacci",
  "version": "1.0.0",
  "main": "src/cli.js"
}
```

File: src/fibonacci.js
```javascript
function fibonacci(n) {
    if (typeof n !== 'number' || n < 0 || !Number.isInteger(n)) {
        throw new Error('Input must be a non-negative integer');
    }
    if (n <= 1) return n;
    let a = 0, b = 1;
    for (let i = 2; i <= n; i++) {
        let temp = a + b;
        a = b;
        b = temp;
    }
    return b;
}

module.exports = { fibonacci };
```

File: src/cli.js
```javascript
const { fibonacci } = require('./fibonacci');

const args = process.argv.slice(2);
const n = args.length > 0 ? parseInt(args[0], 10) : 10;
console.log(`Fibonacci(${n}) = ${fibonacci(n)}`);
```
"""
        res1 = extract_and_validate_code(turn1_raw)
        self.assertTrue(res1.get("valid"))
        self.assertGreaterEqual(len(res1.get("files_to_write", [])), 3)
        paths1 = [f["path"] for f in res1["files_to_write"]]
        self.assertIn("package.json", paths1)
        self.assertNotIn("package.js", paths1)
        self.assertIn("src/fibonacci.js", paths1)
        self.assertIn("src/cli.js", paths1)

        # Turn 2: Two new JS files (memoizedFibonacci.js and benchmark.js)
        turn2_raw = """
Now expanding with memoization and benchmarking:

File: src/memoizedFibonacci.js
```javascript
const memo = new Map();

function memoizedFibonacci(n) {
    if (n <= 1) return n;
    if (memo.has(n)) return memo.get(n);
    const result = memoizedFibonacci(n - 1) + memoizedFibonacci(n - 2);
    memo.set(n, result);
    return result;
}

module.exports = { memoizedFibonacci };
```

File: src/benchmark.js
```javascript
const { fibonacci } = require('./fibonacci');
const { memoizedFibonacci } = require('./memoizedFibonacci');

console.time('Standard');
fibonacci(35);
console.timeEnd('Standard');

console.time('Memoized');
memoizedFibonacci(35);
console.timeEnd('Memoized');
```
"""
        res2 = extract_and_validate_code(turn2_raw)
        self.assertTrue(res2.get("valid"))
        self.assertGreaterEqual(len(res2.get("files_to_write", [])), 2)
        paths2 = [f["path"] for f in res2["files_to_write"]]
        self.assertIn("src/memoizedFibonacci.js", paths2)
        self.assertIn("src/benchmark.js", paths2)

    def test_fence_comma_and_nested_readme_fences_do_not_invert_blocks(self):
        raw_response = """Project: cil-legal-phone-purge

```bash
# Setup environment and dependencies
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

File: requirements.txt

```plaintext
pymongo>=4.6.0
requests>=2.31.0
```

File: .env.example

```ini,
MONGO_URI=mongodb://localhost:27017
TARGET_PHONE=+33612345678
```

File: src/init.py

```python
\"\"\"
CIL Legal Data Purge (RDD) - Phone Number Erasure Package.
\"\"\"
```

File: src/config.py

```python
import os
class AppSettings:
    pass
```

File: src/reachfive_service.py

```python
import requests
class ReachFiveService:
    pass
```

File: README.md

```markdown
# CIL Legal Data Purge (RDD)

## 1. Installation

```bash
python3 -m venv venv
pip install -r requirements.txt
```

2. Execution

```bash
python -m src.purge_orchestrator --phone "+33612345678" --dry-run
```
```
```bash
# Verify file tree structure
ls -la src/
```
"""
        res = extract_and_validate_code(raw_response, workspace_context={"auto_project_dir": True})
        self.assertTrue(res.get("valid"), res.get("validation_notes"))
        files = {f["path"]: f["content"] for f in res.get("files_to_write", [])}

        self.assertIn("cil-legal-phone-purge/requirements.txt", files)
        self.assertIn("cil-legal-phone-purge/.env.example", files)
        self.assertIn("cil-legal-phone-purge/src/__init__.py", files)
        self.assertIn("cil-legal-phone-purge/src/config.py", files)
        self.assertIn("cil-legal-phone-purge/src/reachfive_service.py", files)
        self.assertIn("cil-legal-phone-purge/README.md", files)
        self.assertNotIn("cil-legal-phone-purge/module_9.py", files)
        self.assertNotIn("cil-legal-phone-purge/module_10.py", files)

        self.assertIn("MONGO_URI=mongodb://localhost:27017", files["cil-legal-phone-purge/.env.example"])
        self.assertIn("CIL Legal Data Purge", files["cil-legal-phone-purge/src/__init__.py"])
        self.assertIn("class AppSettings:", files["cil-legal-phone-purge/src/config.py"])
        self.assertIn("class ReachFiveService:", files["cil-legal-phone-purge/src/reachfive_service.py"])
        self.assertIn("## 1. Installation", files["cil-legal-phone-purge/README.md"])
        self.assertIn("ls -la src/", res.get("commands_to_run", []))

    def test_root_relative_paths_ignore_sticky_project_folder(self):
        # Turn 1 wrote into /workspace/caas/...; Turn 2 omits `Project:` and outputs root-relative paths
        raw_mft = """Here is the MFT configuration:

File: mft/config.yml
```yaml
service: mft
port: 9090
```
"""
        res_mft = extract_and_validate_code(
            raw_mft,
            workspace_context={"auto_project_dir": True, "project_name": "caas"},
            user_prompt="Create mft/config.yml",
        )
        self.assertTrue(res_mft.get("valid"), res_mft.get("validation_notes"))
        paths_mft = [f["path"] for f in res_mft["files_to_write"]]
        self.assertEqual(paths_mft, ["mft/config.yml"])
        self.assertNotIn("caas/mft/config.yml", paths_mft)
        self.assertIsNone(res_mft.get("project_name"))

        # Even File: caas/config.yml must not double-prefix to caas/caas/config.yml
        raw_caas = """File: caas/config.yml
```yaml
service: caas
```
"""
        res_caas = extract_and_validate_code(
            raw_caas,
            workspace_context={"auto_project_dir": True, "project_name": "caas"},
        )
        self.assertTrue(res_caas.get("valid"))
        self.assertEqual([f["path"] for f in res_caas["files_to_write"]], ["caas/config.yml"])

        # Explicit `Project: mft` in the current turn overrides any prior `caas`
        raw_explicit = """Project: mft

File: config.yml
```yaml
service: mft
```
"""
        res_explicit = extract_and_validate_code(
            raw_explicit,
            workspace_context={"auto_project_dir": True, "project_name": "caas"},
        )
        self.assertTrue(res_explicit.get("valid"))
        self.assertEqual(res_explicit.get("project_name"), "mft")
        self.assertEqual([f["path"] for f in res_explicit["files_to_write"]], ["mft/config.yml"])

    def test_yaml_list_indentation_repair_and_validation(self):
        # 1. Top-level scalar list and list of mappings from Gemini Web DOM
        raw_yaml = """File: mft/config.yml
```yaml
platodin_support:
- java
- python
flows:
- id: RF001
  name: transfer
- id: RF002
  name: sync
```
"""
        res = extract_and_validate_code(raw_yaml)
        self.assertTrue(res.get("valid"), res.get("validation_notes"))
        fixed = res["files_to_write"][0]["content"]
        self.assertEqual(
            fixed,
            "platodin_support:\n"
            "  - java\n"
            "  - python\n"
            "flows:\n"
            "  - id: RF001\n"
            "    name: transfer\n"
            "  - id: RF002\n"
            "    name: sync",
        )
        self.assertEqual(
            yaml.safe_load(fixed),
            {
                "platodin_support": ["java", "python"],
                "flows": [
                    {"id": "RF001", "name": "transfer"},
                    {"id": "RF002", "name": "sync"},
                ],
            },
        )

        # 2. Nested lists inside list items
        nested_in = (
            "app:\n"
            "  flows:\n"
            "  - id: RF001\n"
            "    tags:\n"
            "    - a\n"
            "    - b\n"
        )
        nested_out = fix_yaml_list_indentation(nested_in)
        self.assertEqual(
            nested_out,
            "app:\n"
            "  flows:\n"
            "    - id: RF001\n"
            "      tags:\n"
            "        - a\n"
            "        - b\n",
        )
        self.assertEqual(yaml.safe_load(nested_out), yaml.safe_load(nested_in))

        # 3. Stripped-to-zero lists under an indented key (previously invalid YAML)
        stripped_scalar = (
            "app:\n"
            "  platodin_support:\n"
            "- java\n"
            "- python\n"
            "  enabled: true\n"
        )
        fixed_scalar = fix_yaml_list_indentation(stripped_scalar)
        self.assertEqual(
            yaml.safe_load(fixed_scalar),
            {"app": {"platodin_support": ["java", "python"], "enabled": True}},
        )

        stripped_map = (
            "mft:\n"
            "  flows:\n"
            "- id: RF001\n"
            "    target: s3\n"
            "  timeout: 30\n"
        )
        fixed_map = fix_yaml_list_indentation(stripped_map)
        self.assertEqual(
            yaml.safe_load(fixed_map),
            {"mft": {"flows": [{"id": "RF001", "target": "s3"}], "timeout": 30}},
        )

        # 4. Block scalars must not be altered
        block_scalar = "description: |\n  items:\n  - keep-me\n"
        self.assertEqual(fix_yaml_list_indentation(block_scalar), block_scalar)

        # 5. Unfixable invalid YAML must fail validation so it isn't written blindly
        invalid_res = extract_and_validate_code("File: broken.yml\n```yaml\nkey: [unclosed\n```\n")
        self.assertFalse(invalid_res.get("valid"))
        self.assertEqual(invalid_res.get("files_to_write"), [])
        self.assertIn("YAML SyntaxError", invalid_res.get("validation_notes", ""))

    def test_yaml_file_key_inside_code_block_not_treated_as_file_header(self):
        clean_gitlab_sops = """File: .gitlab-ci.yml
```yaml
include:
  - project: udb/applications/platodin/libraries/gitlab-ci/platodin-pipelines
    file: pipelines/helm/helm-platodin-app.gitlab-ci.yml
```

File: .sops.yaml
```yaml
creation_rules:
  # Remplacer <version>
  - path_regex: ^java/secret\\.yml$
    azure_keyvault: https://kv-blg-infracelu-weu-shr.vault.azure.net/keys/sops-reachfiveintegration-configurations/<version>
```
"""
        res_clean = extract_and_validate_code(clean_gitlab_sops)
        self.assertTrue(res_clean.get("valid"), res_clean.get("validation_notes"))
        files_clean = {f["path"]: f["content"] for f in res_clean["files_to_write"]}
        self.assertEqual(sorted(files_clean.keys()), [".gitlab-ci.yml", ".sops.yaml"])
        self.assertNotIn("pipelines/helm/helm-platodin-app.gitlab-ci.yml", files_clean)
        self.assertEqual(
            yaml.safe_load(files_clean[".gitlab-ci.yml"]),
            {
                "include": [
                    {
                        "project": "udb/applications/platodin/libraries/gitlab-ci/platodin-pipelines",
                        "file": "pipelines/helm/helm-platodin-app.gitlab-ci.yml",
                    }
                ]
            },
        )
        self.assertEqual(
            yaml.safe_load(files_clean[".sops.yaml"])["creation_rules"][0]["path_regex"],
            "^java/secret\\.yml$",
        )

        # Also guard against scraped YAML tree-viewer noise appearing before the fenced block
        dirty_with_tree = """File: .gitlab-ci.yml

YAML
include
:
0
:
project
:
udb/applications/platodin/libraries/gitlab-ci/platodin-pipelines
file
:
pipelines/helm/helm-platodin-app.gitlab-ci.yml
```yaml
include:
  - project: udb/applications/platodin/libraries/gitlab-ci/platodin-pipelines
    file: pipelines/helm/helm-platodin-app.gitlab-ci.yml
```

File: .sops.yaml

YAML
creation_rules
:
```yaml
creation_rules:
  - path_regex: ^java/secret\\.yml$
    azure_keyvault: https://kv-blg-infracelu-weu-shr.vault.azure.net/keys/sops-reachfiveintegration-configurations/<version>
```
"""
        res_dirty = extract_and_validate_code(dirty_with_tree)
        self.assertTrue(res_dirty.get("valid"), res_dirty.get("validation_notes"))
        files_dirty = {f["path"]: f["content"] for f in res_dirty["files_to_write"]}
        self.assertEqual(sorted(files_dirty.keys()), [".gitlab-ci.yml", ".sops.yaml"])
        self.assertIn("project:", files_dirty[".gitlab-ci.yml"])
        self.assertIn("creation_rules:", files_dirty[".sops.yaml"])


if __name__ == "__main__":
    unittest.main()



