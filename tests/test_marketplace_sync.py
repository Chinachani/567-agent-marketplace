import hashlib
import gzip
import tempfile
import unittest
import subprocess
import json
import threading
from unittest.mock import call, patch
from datetime import date
from pathlib import Path

from marketplace_sync import (
    classify_skill,
    copy_skill_resources,
    next_marketplace_version,
    parse_frontmatter,
    render_skill_document,
    package_digest,
    publish_staged_paths,
    skill_files,
    SKILL_SOURCES,
    unique_slug,
)
import sync_marketplace
from marketplace_contract import validate_mcp_install_auth


class MarketplaceSyncTests(unittest.TestCase):
    def setUp(self):
        fallback = patch.object(sync_marketplace, "INDEX_TRANSLATE_ENABLED", False)
        fallback.start()
        self.addCleanup(fallback.stop)
        sync_marketplace.TRANSLATION_CACHE.clear()
        sync_marketplace.TRANSLATION_SINGLE_FALLBACK_USED = 0
        sync_marketplace.TRANSLATION_FALLBACK_BUDGET_LOGGED = False
        sync_marketplace.TRANSLATION_CIRCUIT_FAILURES = 0
        sync_marketplace.TRANSLATION_CIRCUIT_OPEN = False
        sync_marketplace.TRANSLATION_CIRCUIT_LOGGED = False
        sync_marketplace.INDEX_TRANSLATE_CLIENT = None

    def test_translation_retry_respects_retry_after_header(self):
        error = sync_marketplace.urllib.error.HTTPError(
            "https://api.example.test/chat/completions",
            503,
            "Service Unavailable",
            {"Retry-After": "7"},
            None,
        )
        self.assertEqual(sync_marketplace._translation_retry_delay(error, 0), 7.0)

    def test_translation_timeouts_use_longer_exponential_backoff(self):
        with patch.object(sync_marketplace.random, "uniform", return_value=0.5):
            self.assertEqual(sync_marketplace._translation_retry_delay(TimeoutError("timed out"), 0), 5.5)
            self.assertEqual(sync_marketplace._translation_retry_delay(TimeoutError("timed out"), 1), 10.5)

    def test_repeated_translation_timeouts_open_circuit_and_stop_new_requests(self):
        with patch.object(sync_marketplace, "API_KEY", "test-key"), \
             patch.object(sync_marketplace, "TRANSLATION_CIRCUIT_FAILURE_LIMIT", 1), \
             patch.object(sync_marketplace.urllib.request, "urlopen", side_effect=TimeoutError("timed out")) as urlopen, \
             patch.object(sync_marketplace.time, "sleep"):
            with self.assertRaises(sync_marketplace.TranslationCircuitOpen):
                sync_marketplace._request_translation([], 512)
            with self.assertRaises(sync_marketplace.TranslationCircuitOpen):
                sync_marketplace._request_translation([], 512)
        urlopen.assert_called_once()

    def test_manifest_serializer_keeps_entries_compact_and_round_trips(self):
        manifest = {
            "schemaVersion": 3,
            "name": "test",
            "abilities": [
                {"type": "mcp", "slug": "first", "detail": {"i18n": {"en": {"name": "First"}}}},
                {"type": "skill", "slug": "second"},
            ],
        }
        serialized = sync_marketplace.serialize_manifest(manifest)
        self.assertEqual(json.loads(serialized), manifest)
        self.assertIn('    {"type":"mcp","slug":"first"', serialized)
        self.assertLess(len(serialized.encode()), len(json.dumps(manifest, indent=2, ensure_ascii=False).encode()))

    def test_manifest_serializer_rejects_files_over_safe_push_limit(self):
        with patch.object(sync_marketplace, "MAX_MANIFEST_BYTES", 10):
            with self.assertRaisesRegex(ValueError, "Shard the discovery catalog"):
                sync_marketplace.serialize_manifest({"schemaVersion": 3, "abilities": [{"slug": "too-large"}]})

    def test_frontmatter_reads_folded_description(self):
        fields, body = parse_frontmatter(
            "---\nname: example\ndescription: >-\n  A useful first line\n  with a continuation.\nversion: 2.0\n---\n# Body\n"
        )
        self.assertEqual(fields["description"], "A useful first line with a continuation.")
        self.assertEqual(fields["version"], "2.0")
        self.assertIn("# Body", body)

    def test_skill_discovery_keeps_github_plugin_skills_and_skips_hidden_paths(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "skills" / "visible").mkdir(parents=True)
            (root / ".github" / "plugins" / "visible-plugin").mkdir(parents=True)
            (root / ".github" / "plugins" / ".hidden").mkdir(parents=True)
            (root / "skills" / "visible" / "SKILL.md").write_text("# visible", encoding="utf-8")
            (root / ".github" / "plugins" / "visible-plugin" / "SKILL.md").write_text("# plugin", encoding="utf-8")
            (root / ".github" / "plugins" / ".hidden" / "SKILL.md").write_text("# hidden", encoding="utf-8")
            discovered = skill_files(root, ("skills", ".github/plugins"))
            self.assertEqual({path.parent.name for path in discovered}, {"visible", "visible-plugin"})

    def test_category_classification_uses_skill_metadata(self):
        self.assertEqual(classify_skill("figma-review", "Figma Review", "Review a UI design", "skills/figma"), "Design")
        self.assertEqual(classify_skill("meeting-notes", "Meeting Notes", "Summarize meetings", "skills/notes"), "Productivity")

    def test_category_classification_covers_common_upstream_skill_titles(self):
        samples = (
            ("deploy", "Deploy", "IaC execution and health verification", "Development"),
            ("wiki-vitepress", "Wiki Vitepress", "Build a static site", "Web"),
            ("agent-supply-chain", "Agent Supply Chain", "Verify plugin integrity", "Security"),
            ("qdrant-monitoring", "Qdrant Monitoring", "Tune query performance", "Database"),
            ("arize-evaluator", "Arize Evaluator", "Run model evaluations", "Research"),
            ("power-bi-dax-optimization", "Power BI DAX Optimization", "Improve formulas", "Data"),
            ("create-readme", "Create Readme", "Generate a project overview", "Documents"),
            ("memory-merger", "Memory Merger", "Merge lessons into instructions", "Productivity"),
            ("wechat-hotspot-publisher", "Wechat Hotspot Publisher", "Publish selected content", "Writing"),
            ("doublecheck", "Doublecheck", "Evidence-backed verification with web search", "Research"),
            ("playwright-automation-fill-in-form", "Playwright Automation Fill In Form", "Automate a form using MCP", "Development"),
            ("csharp-async", "Csharp Async", "Best practices for async code", "Development"),
            ("spring-boot-testing", "Spring Boot Testing", "Testing techniques", "Development"),
            ("phoenix-evals", "Phoenix Evals", "Build evaluators for LLM apps", "Research"),
            ("context-engineering", "Context Engineering", "Improve agent context", "Productivity"),
            ("apple-appstore-reviewer", "Apple Appstore Reviewer", "Review app code against store requirements", "Development"),
            ("from-the-other-side-wiggins", "From The Other Side Wiggins", "Narrative and synthesis profile", "Writing"),
            ("suggest-awesome-github-copilot-skills", "Suggest Awesome Github Copilot Skills", "Suggest relevant skills", "Productivity"),
            ("vardoger-analyze", "Vardoger Analyze", "Personalize the Copilot assistant", "Productivity"),
        )
        for slug, name, description, expected in samples:
            with self.subTest(slug=slug):
                self.assertEqual(classify_skill(slug, name, description, "skills/example"), expected)

    def test_category_classification_prefers_title_and_respects_word_boundaries(self):
        self.assertEqual(
            classify_skill("design-review", "Design Review", "Check security compliance", "skills/example"),
            "Design",
        )
        self.assertEqual(classify_skill("metadata-cleanup", "Metadata Cleanup", "Clean metadata", "skills/example"), "Skills")
        self.assertEqual(classify_skill("database-guide", "Database Guide", "Use a data store", "skills/example"), "Database")

    def test_slug_collision_gets_deterministic_source_suffix(self):
        used = {"code-review"}
        self.assertEqual(unique_slug("code-review", "microsoft/skills", used), "code-review-microsoft")

    def test_resource_copy_preserves_nested_files_but_not_symlinks(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            destination = root / "destination"
            (source / "references").mkdir(parents=True)
            (source / "references" / "guide.md").write_text("guide", encoding="utf-8")
            (source / ".private").write_text("hidden", encoding="utf-8")
            external = root / "outside.txt"
            external.write_text("outside", encoding="utf-8")
            (source / "external.txt").symlink_to(external)
            copy_skill_resources(source, destination)
            self.assertEqual((destination / "references" / "guide.md").read_text(encoding="utf-8"), "guide")
            self.assertFalse((destination / ".private").exists())
            self.assertFalse((destination / "external.txt").exists())

    def test_catalog_version_changes_only_when_abilities_change(self):
        abilities = [{"slug": "one"}]
        today = date(2026, 10, 4)
        previous = {"marketplaceVersion": "2026.10.04.1", "abilities": abilities}
        self.assertEqual(next_marketplace_version(abilities, previous, today), "2026.10.04.1")
        self.assertEqual(next_marketplace_version(abilities + [{"slug": "two"}], previous, today), "2026.10.04.2")

    def test_automatic_sources_have_declared_mit_licenses(self):
        self.assertEqual(
            {source["repository"] for source in SKILL_SOURCES},
            {"microsoft/skills", "github/awesome-copilot", "addyosmani/agent-skills"},
        )
        self.assertTrue(all(source["license"] == "MIT" for source in SKILL_SOURCES))

    def test_skill_mirror_writes_category_resources_and_upstream_attribution(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_root = root / "upstream"
            skill_dir = source_root / "skills" / "ui-review"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                "---\nname: ui-review\ndescription: Review user interface designs\nversion: 1.2.0\n---\n# Review\n",
                encoding="utf-8",
            )
            (skill_dir / "references").mkdir()
            (skill_dir / "references" / "guide.md").write_text("guide", encoding="utf-8")
            (source_root / "LICENSE").write_text("MIT License", encoding="utf-8")
            destination_root = root / "generated"
            original_destination = sync_marketplace.SKILLS_DEST_DIR
            sync_marketplace.SKILLS_DEST_DIR = destination_root
            try:
                ability = sync_marketplace.write_skill(
                    {
                        "repository": "microsoft/skills",
                        "display_name": "Microsoft",
                        "license": "MIT",
                        "license_file": "LICENSE",
                    },
                    source_root,
                    skill_dir / "SKILL.md",
                    set(),
                )
            finally:
                sync_marketplace.SKILLS_DEST_DIR = original_destination

            self.assertEqual(ability["category"], "Design")
            self.assertEqual(ability["source"]["repository"], "microsoft/skills")
            self.assertEqual((destination_root / "ui-review" / "references" / "guide.md").read_text(encoding="utf-8"), "guide")
            self.assertEqual((destination_root / "ui-review" / "UPSTREAM-LICENSE.txt").read_text(encoding="utf-8"), "MIT License")
            self.assertIn("microsoft/skills", (destination_root / "ui-review" / "ATTRIBUTION.md").read_text(encoding="utf-8"))

    def test_unchanged_english_description_reuses_previous_translation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            skill_dir = root / "skills" / "ui-review"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                "---\nname: ui-review\ndescription: Review user interface designs\n---\n# Review\n",
                encoding="utf-8",
            )
            destination_root = root / "generated"
            original_destination = sync_marketplace.SKILLS_DEST_DIR
            original_api_key = sync_marketplace.API_KEY
            original_translate = sync_marketplace.translate_to_chinese
            sync_marketplace.SKILLS_DEST_DIR = destination_root
            sync_marketplace.API_KEY = "test-key"
            sync_marketplace.translate_to_chinese = lambda _text: self.fail("translation should be reused")
            try:
                ability = sync_marketplace.write_skill(
                    {"repository": "microsoft/skills", "display_name": "Microsoft", "license": "MIT"},
                    root,
                    skill_dir / "SKILL.md",
                    set(),
                    {
                        "ui-review": {
                            "description": "复核界面设计",
                            "detail": {
                                "i18n": {
                                    "en": {"description": "Review user interface designs"},
                                    "zh": {"description": "复核界面设计"},
                                }
                            },
                        }
                    },
                )
            finally:
                sync_marketplace.SKILLS_DEST_DIR = original_destination
                sync_marketplace.API_KEY = original_api_key
                sync_marketplace.translate_to_chinese = original_translate

            self.assertEqual(ability["description"], "复核界面设计")

    def test_unlicensed_anbeime_entries_are_quarantined(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            skill_dir = root / "security-review"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("# old", encoding="utf-8")
            original_destination = sync_marketplace.SKILLS_DEST_DIR
            sync_marketplace.SKILLS_DEST_DIR = root
            try:
                preserved = sync_marketplace.preserve_legacy_anbeime_abilities(
                    {
                        "abilities": [
                            {
                                "type": "skill",
                                "slug": "security-review",
                                "name": "Security Review",
                                "description": "Check security and privacy",
                                "author": "anbeime / 567 Agent",
                                "source": {"path": "skills/security-review"},
                            }
                        ]
                    },
                    set(),
                )
            finally:
                sync_marketplace.SKILLS_DEST_DIR = original_destination
            self.assertEqual(preserved, [])


    def test_frontmatter_handles_bom_crlf_quotes_and_delimiter(self):
        fields, body = parse_frontmatter('\ufeff---\r\nname: "quoted\\nname"\r\ndescription: plain # comment\r\n---\r\nBody')
        self.assertEqual(fields["name"], "quoted\nname")
        self.assertEqual(fields["description"], "plain")
        self.assertEqual(body, "Body")
        self.assertEqual(parse_frontmatter("---\nname: x\n---invalid\nBody")[0], {})

    def test_classification_does_not_match_word_fragments_or_repository_names(self):
        self.assertEqual(classify_skill("meeting-notes", "Meeting Notes", "Build meeting summaries", ".github/skills/meeting-notes"), "Productivity")
        self.assertEqual(classify_skill("frontend-design", "Frontend Design", "Create UI designs with secure code", "skills/frontend-design"), "Design")
        self.assertEqual(classify_skill("image-editor", "Image Editor", "Create pictures", ".github/plugins/image-editor"), "Media")

    def test_discovery_does_not_traverse_symlinked_directories(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "outside").mkdir()
            (root / "outside" / "SKILL.md").write_text("# external")
            (root / "skills").mkdir()
            (root / "skills" / "linked").symlink_to(root / "outside", target_is_directory=True)
            self.assertEqual(skill_files(root, ("skills",)), [])

    def test_package_digest_changes_when_only_supporting_file_changes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "SKILL.md").write_text("# unchanged")
            support = root / "helper.py"
            support.write_text("old")
            before = package_digest(root)
            support.write_text("new")
            self.assertNotEqual(package_digest(root), before)

    def test_publisher_rolls_back_every_output_on_partial_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            old_one, old_two = root / "one", root / "two"
            new_one, new_two = root / "staged-one", root / "staged-two"
            for path, text in ((old_one, "old one"), (old_two, "old two"), (new_one, "new one"), (new_two, "new two")):
                path.write_text(text)
            original = Path.rename
            def fail_second(path, target):
                if path == new_two:
                    raise OSError("simulated replace failure")
                return original(path, target)
            with patch.object(Path, "rename", fail_second):
                with self.assertRaises(OSError):
                    publish_staged_paths([(new_one, old_one), (new_two, old_two)], root / "backup")
            self.assertEqual(old_one.read_text(), "old one")
            self.assertEqual(old_two.read_text(), "old two")

    def test_unknown_skill_license_requires_review(self):
        with self.assertRaises(ValueError):
            sync_marketplace.resolve_skill_license(Path("/missing"), "Proprietary")

    def test_license_reference_resolves_local_apache_license(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "LICENSE.txt").write_text("Apache License\nVersion 2.0")
            self.assertEqual(sync_marketplace.resolve_skill_license(root, "Complete terms in LICENSE.txt"), "Apache-2.0")

    def test_failed_translation_is_retried_and_stale_resources_are_removed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            skill = root / "upstream" / "skills" / "design-review"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: design-review\ndescription: Review UI design\n---\n# Body")
            generated = root / "generated"
            source = {"repository": "microsoft/skills", "display_name": "Microsoft", "license": "MIT"}
            with patch.object(sync_marketplace, "SKILLS_DEST_DIR", generated):
                with patch.object(sync_marketplace, "translate_to_chinese", return_value="Review UI design"):
                    first = sync_marketplace.write_skill(source, root / "upstream", skill / "SKILL.md", set())
                (generated / first["slug"] / "obsolete.txt").write_text("remove me")
                with patch.object(sync_marketplace, "translate_to_chinese", return_value="复核界面设计") as translate:
                    second = sync_marketplace.write_skill(source, root / "upstream", skill / "SKILL.md", {first["slug"]}, {first["slug"]: first})
                translate.assert_called_once()
                self.assertEqual(second["description"], "复核界面设计")
                self.assertFalse((generated / first["slug"] / "obsolete.txt").exists())
                self.assertEqual(second["configVersion"], first["configVersion"] + 1)
                with patch.object(sync_marketplace, "translate_to_chinese", side_effect=AssertionError("must reuse cache")):
                    third = sync_marketplace.write_skill(source, root / "upstream", skill / "SKILL.md", {second["slug"]}, {second["slug"]: second})
                self.assertEqual(third, second)

    def test_existing_slug_survives_new_source_collision_and_upstream_name_change(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            skill = root / "upstream" / "skills" / "review"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: renamed-review\ndescription: Review code\n---\n# Body")
            old = {"type": "skill", "slug": "code-review-microsoft", "configVersion": 3, "source": {"repository": "microsoft/skills", "upstreamPath": "skills/review/SKILL.md"}}
            with patch.object(sync_marketplace, "SKILLS_DEST_DIR", root / "generated"), patch.object(sync_marketplace, "API_KEY", ""):
                item = sync_marketplace.write_skill({"repository": "microsoft/skills", "display_name": "Microsoft", "license": "MIT"}, root / "upstream", skill / "SKILL.md", {"code-review", old["slug"]}, {old["slug"]: old})
            self.assertEqual(item["slug"], old["slug"])
            self.assertEqual(item["configVersion"], 4)

    def test_upstream_failure_leaves_all_existing_outputs_unchanged(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "skills" / "legacy").mkdir(parents=True)
            (root / "skills" / "legacy" / "SKILL.md").write_text("old skill")
            (root / "mcps").mkdir()
            (root / "marketplace.json").write_text('{"marketplaceVersion":"1","abilities":[]}')
            (root / "mcp-curation.json").write_text("{}")
            before = package_digest(root)
            with patch.object(sync_marketplace, "REPO_ROOT", root), patch.object(sync_marketplace, "SKILLS_DEST_DIR", root / "skills"), patch.object(sync_marketplace, "MCPS_DEST_DIR", root / "mcps"), patch.object(sync_marketplace, "checkout_source", side_effect=subprocess.CalledProcessError(1, "git clone")):
                with self.assertRaises(subprocess.CalledProcessError):
                    sync_marketplace.main()
            self.assertEqual(package_digest(root), before)

    def test_mirror_preserves_tool_permissions_and_nested_runtime_metadata(self):
        original = "---\nname: old\ndescription: >-\n  original text\nallowed-tools: Bash Read\ncompatibility: Requires Python\nmetadata:\n  author: Original Author\n  version: 2.0\n---\n# Body\n"
        rendered = render_skill_document(original, {"name": "new", "description": "中文说明"})
        self.assertIn("allowed-tools: Bash Read", rendered)
        self.assertIn("compatibility: Requires Python", rendered)
        self.assertIn("metadata:\n  author: Original Author\n  version: 2.0", rendered)
        self.assertNotIn("original text", rendered)
        self.assertEqual(parse_frontmatter(rendered)[0]["name"], "new")
        self.assertEqual(parse_frontmatter(original)[0]["metadata.author"], "Original Author")
        self.assertEqual(parse_frontmatter(original)[0]["metadata.version"], "2.0")

    def test_skipped_update_keeps_the_previous_package(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            skill = root / "upstream" / "skills" / "review"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: code-review\ndescription: Review code\n---\n# Body")
            source = {"repository": "microsoft/skills", "display_name": "Microsoft", "license": "MIT"}
            destination = root / "generated"
            with patch.object(sync_marketplace, "SKILLS_DEST_DIR", destination), patch.object(sync_marketplace, "API_KEY", ""):
                first = sync_marketplace.write_skill(source, root / "upstream", skill / "SKILL.md", set())
                before = package_digest(destination / first["slug"])
                with patch.object(sync_marketplace, "copy_skill_resources", side_effect=ValueError("oversized resource")):
                    second = sync_marketplace.write_skill(source, root / "upstream", skill / "SKILL.md", {first["slug"]}, {first["slug"]: first})
            self.assertIsNone(second)
            self.assertEqual(package_digest(destination / first["slug"]), before)
            self.assertEqual([path.name for path in destination.iterdir()], [first["slug"]])

    def test_curated_python_mcps_use_python_packages(self):
        mcps = {item["slug"]: item for item in sync_marketplace.CURATED_MCPS}
        self.assertEqual(mcps["fetch"]["server"], {"type": "stdio", "command": "uvx", "args": ["mcp-server-fetch"]})
        self.assertIn("--db-path", mcps["sqlite"]["server"]["args"])

    def test_brave_package_declares_the_required_key_in_the_published_install_config(self):
        repo = sync_marketplace.REPO_ROOT
        brave = next(item for item in sync_marketplace.CURATED_MCPS if item["slug"] == "brave-search")
        old = {"configVersion": 2, "source": {"contentSha256": "old-digest"}}
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp)
            with patch.object(sync_marketplace, "MCPS_DEST_DIR", destination):
                record = sync_marketplace.write_mcp_record(brave, {"brave-search": old}, {})
            package = destination / "brave-search" / "mcp.json"
            config = json.loads(package.read_text(encoding="utf-8"))
            self.assertEqual(config["server"]["args"], [
                "-y", f"@brave/brave-search-mcp-server@{record['version']}", "--transport", "stdio",
            ])
            self.assertEqual(config["parameters"], [{
                "key": "BRAVE_API_KEY", "label": "Brave Search API Key", "required": True,
                "secret": True, "helpUrl": "https://brave.com/search/api/",
            }])
            self.assertEqual(record["configVersion"], old["configVersion"] + 1)
            self.assertEqual(record["source"]["contentSha256"], package_digest(package.parent))
            self.assertEqual(package.read_bytes(), (repo / record["source"]["path"] / "mcp.json").read_bytes())
            for path in ("marketplace.json", ".567agent/marketplace.json", ".vetta/marketplace.json"):
                manifest = json.loads((repo / path).read_text(encoding="utf-8"))
                published = next(item for item in manifest["abilities"] if item["slug"] == "brave-search")
                self.assertEqual(published, record)

    def test_curated_authenticated_packages_have_a_supported_setup_and_fail_without_it(self):
        repo = sync_marketplace.REPO_ROOT
        curation = json.loads((repo / "mcp-curation.json").read_text(encoding="utf-8"))
        for mcp in sync_marketplace.CURATED_MCPS:
            slug = mcp["slug"]
            metadata = curation[slug]
            if metadata["authentication"] not in {"api-key", "credentials", "oauth"}:
                continue
            with self.subTest(slug=slug), tempfile.TemporaryDirectory() as temp:
                destination = Path(temp)
                with patch.object(sync_marketplace, "MCPS_DEST_DIR", destination):
                    record = sync_marketplace.write_mcp_record(mcp, {}, {})
                    package = destination / slug / "mcp.json"
                    self.assertEqual(package.read_bytes(), (repo / record["source"]["path"] / "mcp.json").read_bytes())
                    written = package.read_bytes()
                    broken = {**mcp, "parameters": [], "browserAuth": False}
                    with self.assertRaisesRegex(ValueError, "requires"):
                        sync_marketplace.write_mcp_record(broken, {}, {})
                    self.assertEqual(package.read_bytes(), written)

    def test_mcp_install_auth_rejects_optional_keys_and_unencrypted_remote_credentials(self):
        parameter = {"key": "Authorization", "label": "Token", "secret": True}
        server = {"type": "http", "url": "https://mcp.example.com"}
        with self.assertRaisesRegex(ValueError, "required secret"):
            validate_mcp_install_auth({"server": server, "parameters": [parameter]}, "api-key")
        with self.assertRaisesRegex(ValueError, "require HTTPS"):
            validate_mcp_install_auth({
                "server": {**server, "url": "http://mcp.example.com"},
                "parameters": [{**parameter, "required": True}],
            }, "credentials")
        validate_mcp_install_auth({"server": server, "browserAuth": True}, "oauth")

    def test_official_mcp_upstreams_are_explicit_and_supported(self):
        upstreams = {item["slug"]: item for item in sync_marketplace.MCP_UPSTREAM_SERVERS}
        self.assertEqual(set(upstreams), {"filesystem", "fetch", "memory", "git", "sequential-thinking", "time"})
        curated = {item["slug"] for item in sync_marketplace.CURATED_MCPS}
        self.assertTrue(set(upstreams).issubset(curated))

    def test_mcp_upstream_package_metadata_maps_to_pinned_commands(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            npm_dir = root / "src" / "memory"
            npm_dir.mkdir(parents=True)
            (npm_dir / "package.json").write_text(json.dumps({
                "name": "@modelcontextprotocol/server-memory",
                "version": "1.2.3",
                "description": "A memory MCP server",
                "license": "SEE LICENSE IN LICENSE",
            }), encoding="utf-8")
            npm = sync_marketplace.read_mcp_upstream_server(root, {
                "slug": "memory", "path": "src/memory", "name": "Memory",
                "category": "System", "tags": ["memory"],
            })
            self.assertEqual(npm["server"], {
                "type": "stdio", "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-memory@1.2.3"],
            })

            python_dir = root / "src" / "git"
            python_dir.mkdir(parents=True)
            (python_dir / "pyproject.toml").write_text(
                '[project]\nname = "mcp-server-git"\nversion = "2.3.4"\n'
                'description = "A Git MCP server"\nlicense = { text = "MIT" }\n',
                encoding="utf-8",
            )
            python_server = sync_marketplace.read_mcp_upstream_server(root, {
                "slug": "git", "path": "src/git", "name": "Git",
                "category": "Development", "tags": ["git"],
            })
            self.assertEqual(python_server["server"], {
                "type": "stdio", "command": "uvx", "args": ["mcp-server-git==2.3.4"],
            })

    def test_mcp_translations_reuse_unchanged_cache_and_refresh_changed_text(self):
        previous = {
            "filesystem": {
                "description": "本地文件操作服务",
                "detail": {"i18n": {
                    "en": {"description": "Filesystem operations"},
                    "zh": {"description": "本地文件操作服务"},
                }},
            }
        }
        servers = {
            "filesystem": {"description_en": "Filesystem operations"},
            "git": {"description_en": "Read and search Git repositories"},
        }
        with patch.object(sync_marketplace, "API_KEY", "test-key"), patch.object(
            sync_marketplace, "translate_to_chinese", return_value="读取并搜索 Git 仓库"
        ) as translate:
            translated = sync_marketplace.translate_mcp_descriptions(servers, previous)
        self.assertEqual(translated, {
            "filesystem": "本地文件操作服务",
            "git": "读取并搜索 Git 仓库",
        })
        translate.assert_called_once_with("Read and search Git repositories")

    def test_translation_batches_translate_all_pending_items_past_old_limit(self):
        texts = [f"English description {index}" for index in range(1005)]
        with patch.object(sync_marketplace, "API_KEY", "test-key"), \
             patch.object(sync_marketplace, "MAX_TRANSLATIONS_PER_SYNC", 200_000), \
             patch.object(sync_marketplace, "TRANSLATION_BATCH_ITEMS", 24), \
             patch.object(sync_marketplace, "_translate_batch", side_effect=lambda group: [f"中文 {text}" for text in group]) as batch:
            translated = sync_marketplace.translate_texts(texts, "test descriptions")
        self.assertEqual(len(translated), len(texts))
        self.assertTrue(all(value.startswith("中文 ") for value in translated))
        self.assertEqual(sum(len(call.args[0]) for call in batch.call_args_list), len(texts))

    def test_translation_checkpoint_is_not_blocked_by_an_earlier_slow_batch(self):
        slow_started = threading.Event()
        release_slow = threading.Event()
        slow_finished = threading.Event()
        checkpoint_states = []

        def translate(group):
            if group == ["slow"]:
                slow_started.set()
                self.assertTrue(release_slow.wait(timeout=2))
                slow_finished.set()
            else:
                self.assertTrue(slow_started.wait(timeout=2))
            return ["中文译文"]

        def checkpoint():
            checkpoint_states.append(slow_finished.is_set())
            release_slow.set()

        with patch.object(sync_marketplace, "API_KEY", "test-key"), \
             patch.object(sync_marketplace, "TRANSLATION_WORKERS", 2), \
             patch.object(sync_marketplace, "TRANSLATION_BATCH_ITEMS", 1), \
             patch.object(sync_marketplace, "TRANSLATION_CHECKPOINT_BATCHES", 1), \
             patch.object(sync_marketplace, "_translate_batch", side_effect=translate), \
             patch.object(sync_marketplace, "_persist_translation_checkpoint", side_effect=checkpoint):
            translated = sync_marketplace.translate_texts(["slow", "fast"], "test descriptions")
        self.assertEqual(translated, ["中文译文", "中文译文"])
        self.assertEqual(checkpoint_states[0], False)

    def test_translation_cache_is_bounded_and_evicts_least_recently_used_first(self):
        sync_marketplace.TRANSLATION_CACHE.update({
            "oldest": "最旧译文",
            "recent": "最近使用译文",
            "newest": "最新译文",
        })
        with patch.object(sync_marketplace, "TRANSLATION_CACHE_MAX_ENTRIES", 2), \
             patch.object(sync_marketplace, "TRANSLATION_CACHE_MAX_BYTES", 10_000):
            self.assertEqual(sync_marketplace._prune_translation_cache(), 1)
        self.assertEqual(list(sync_marketplace.TRANSLATION_CACHE), ["recent", "newest"])

    def test_translation_cache_hits_refresh_recency(self):
        source = "Frequently reused source"
        key = hashlib.sha256(source.encode("utf-8")).hexdigest()
        sync_marketplace.TRANSLATION_CACHE.update({"older": "旧译文", key: "常用译文"})
        with patch.object(sync_marketplace, "API_KEY", "test-key"):
            self.assertEqual(sync_marketplace.translate_texts([source], "test descriptions"), ["常用译文"])
        self.assertEqual(list(sync_marketplace.TRANSLATION_CACHE)[-1], key)

    def test_translation_cache_obeys_serialized_byte_limit(self):
        large_value = "较长译文" * 20
        sync_marketplace.TRANSLATION_CACHE.update({"small": "短译文", "large": large_value})
        max_bytes = len(json.dumps({"large": large_value}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        with patch.object(sync_marketplace, "TRANSLATION_CACHE_MAX_ENTRIES", 100), \
             patch.object(sync_marketplace, "TRANSLATION_CACHE_MAX_BYTES", max_bytes):
            sync_marketplace._prune_translation_cache()
        payload = json.dumps(sync_marketplace.TRANSLATION_CACHE, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(payload), max_bytes)
        self.assertEqual(list(sync_marketplace.TRANSLATION_CACHE), ["large"])

    def test_translation_batch_parses_json_array_without_reordering(self):
        content = json.dumps([
            {"id": 1, "translation": "第二条中文"},
            {"id": 0, "translation": "第一条中文"},
        ], ensure_ascii=False)
        with patch.object(sync_marketplace, "_request_translation", return_value=content):
            self.assertEqual(
                sync_marketplace._translate_batch(["First description", "Second description"]),
                ["第一条中文", "第二条中文"],
            )

    def test_translation_batch_falls_back_when_ids_are_missing_or_duplicated(self):
        invalid_responses = (
            json.dumps([{"id": 0, "translation": "第一条中文"}, {"id": 0, "translation": "错位中文"}], ensure_ascii=False),
            json.dumps([{"id": 0, "translation": "第一条中文"}], ensure_ascii=False),
        )
        for response in invalid_responses:
            with self.subTest(response=response), \
                 patch.object(sync_marketplace, "_request_translation", return_value=response), \
                 patch.object(sync_marketplace, "translate_to_chinese", side_effect=["第一条中文", "第二条中文"]) as translate:
                self.assertEqual(
                    sync_marketplace._translate_batch(["First description", "Second description"]),
                    ["第一条中文", "第二条中文"],
                )
                self.assertEqual(translate.call_count, 2)

    def test_translation_batch_caps_single_item_recovery_calls(self):
        response = "not valid JSON"
        with patch.object(sync_marketplace, "TRANSLATION_SINGLE_FALLBACK_BUDGET", 1), \
             patch.object(sync_marketplace, "_request_translation", return_value=response), \
             patch.object(sync_marketplace, "translate_to_chinese", return_value="单条译文") as translate:
            self.assertEqual(sync_marketplace._translate_batch(["First", "Second"]), ["First", "Second"])
        translate.assert_not_called()
        self.assertEqual(sync_marketplace.TRANSLATION_SINGLE_FALLBACK_USED, 0)

    def test_confirmed_proper_name_resumes_without_retry_or_description_cache_pollution(self):
        name = "eVoost AI"
        with tempfile.TemporaryDirectory() as temp:
            checkpoint = Path(temp) / "translation-cache.json.gz"
            with patch.object(sync_marketplace, "API_KEY", "test-key"), patch.object(
                sync_marketplace, "_request_translation", return_value=json.dumps([
                    {"id": 0, "translation": name, "keepOriginal": True}
                ])
            ) as request, patch.object(sync_marketplace, "translate_to_chinese") as fallback:
                self.assertEqual(sync_marketplace.translate_texts([name], "names", names=True), [name])
                request.assert_called_once()
                fallback.assert_not_called()
            self.assertEqual(sync_marketplace.TRANSLATION_SINGLE_FALLBACK_USED, 0)
            sync_marketplace.write_translation_checkpoint(checkpoint)
            sync_marketplace.TRANSLATION_CACHE.clear()
            sync_marketplace.load_translation_checkpoint(checkpoint)
            with patch.object(sync_marketplace, "API_KEY", "test-key"), patch.object(
                sync_marketplace, "_request_translation"
            ) as request:
                self.assertEqual(sync_marketplace.translate_texts([name], "names", names=True), [name])
                request.assert_not_called()
            # The identical text used as prose must still require a Chinese result.
            with patch.object(sync_marketplace, "API_KEY", "test-key"), patch.object(
                sync_marketplace, "translate_to_chinese", return_value="智能服务"
            ) as translate:
                self.assertEqual(sync_marketplace.translate_texts([name], "descriptions"), ["智能服务"])
                translate.assert_called_once_with(name)

    def test_name_batches_preserve_identity_by_id_and_require_explicit_exact_confirmation(self):
        good = json.dumps([
            {"id": 1, "translation": "文件系统工具"},
            {"id": 0, "translation": "eVoost AI", "keepOriginal": True},
        ])
        with patch.object(sync_marketplace, "_request_translation", return_value=good):
            result = sync_marketplace._translate_batch(["eVoost AI", "Filesystem tools"], names=True)
        self.assertEqual(result, ["eVoost AI", "文件系统工具"])
        self.assertEqual(result.preserved_names, {0})
        for response in (
            [{"id": 0, "translation": "eVoost AI"}],
            [{"id": 0, "translation": "Different brand", "keepOriginal": True}],
            [{"id": 0, "translation": "eVoost AI", "keepOriginal": "true"}],
            [{"id": 1, "translation": "eVoost AI", "keepOriginal": True}],
        ):
            with self.subTest(response=response), patch.object(
                sync_marketplace, "_request_translation", return_value=json.dumps(response)
            ), patch.object(sync_marketplace, "translate_to_chinese", return_value="eVoost AI"):
                result = sync_marketplace._translate_batch(["eVoost AI"], names=True)
                self.assertFalse(result.preserved_names)

    def test_failed_name_requests_are_not_persisted_as_successful_preservations(self):
        for error in (TimeoutError("timeout"), sync_marketplace.TranslationCircuitOpen("open")):
            with self.subTest(error=error), patch.object(sync_marketplace, "API_KEY", "test-key"), patch.object(
                sync_marketplace, "_request_translation", side_effect=error
            ):
                self.assertEqual(sync_marketplace.translate_texts(["eVoost AI"], "names", names=True), ["eVoost AI"])
                self.assertEqual(sync_marketplace.TRANSLATION_CACHE, {})

    def test_legacy_chinese_name_cache_is_reused_and_bad_preservation_checkpoints_are_ignored(self):
        name = "Example Brand"
        digest = hashlib.sha256(name.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as temp:
            checkpoint = Path(temp) / "translation-cache.json.gz"
            checkpoint.write_bytes(gzip.compress(json.dumps({
                digest: "示例品牌", "name:" + digest: "Wrong name", "bad": "English only"
            }).encode()))
            sync_marketplace.load_translation_checkpoint(checkpoint)
        self.assertEqual(dict(sync_marketplace.TRANSLATION_CACHE), {digest: "示例品牌"})
        with patch.object(sync_marketplace, "API_KEY", "test-key"), patch.object(sync_marketplace, "_translate_batch") as batch:
            self.assertEqual(sync_marketplace.translate_texts([name], "names", names=True), ["示例品牌"])
            batch.assert_not_called()

    def test_single_translation_token_limit_scales_with_source_length(self):
        with patch.object(sync_marketplace, "API_KEY", "test-key"), patch.object(
            sync_marketplace, "_request_translation", return_value="中文译文"
        ) as request:
            self.assertEqual(sync_marketplace.translate_to_chinese("A" * 837), "中文译文")
        self.assertEqual(request.call_args.args[1], 1674)

    def test_translation_cache_reuses_only_exact_source_hash(self):
        source = "A stable source description"
        changed = "A changed source description"
        key = hashlib.sha256(source.encode("utf-8")).hexdigest()
        sync_marketplace.TRANSLATION_CACHE[key] = "稳定的源描述"
        with patch.object(sync_marketplace, "API_KEY", "test-key"), patch.object(
            sync_marketplace, "TRANSLATION_CHECKPOINT_BATCHES", 1
        ), patch.object(sync_marketplace, "_translate_batch", return_value=["已翻译的新描述"]) as batch, patch.object(
            sync_marketplace, "_persist_translation_checkpoint"
        ) as persist:
            self.assertEqual(
                sync_marketplace.translate_texts([source, changed], "test descriptions"),
                ["稳定的源描述", "已翻译的新描述"],
            )
        batch.assert_called_once_with([changed])
        persist.assert_called_once_with()

    def test_translation_checkpoint_loads_only_valid_chinese_values(self):
        source = "A resumable source"
        key = hashlib.sha256(source.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "translation-cache.json.gz"
            with gzip.open(path, "wt", encoding="utf-8") as handle:
                json.dump({key: "可恢复的译文", "bad": "English only"}, handle)
            sync_marketplace.load_translation_checkpoint(path)
        self.assertEqual(sync_marketplace.TRANSLATION_CACHE, {key: "可恢复的译文"})

    def test_translation_checkpoint_ignores_corrupt_compressed_data(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "translation-cache.json.gz"
            path.write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff\x06" + b"\x00" * 8)
            sync_marketplace.TRANSLATION_CACHE.clear()
            sync_marketplace.load_translation_checkpoint(path)
        self.assertEqual(sync_marketplace.TRANSLATION_CACHE, {})

    def test_translation_checkpoint_is_published_to_catalog_worktree(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            bare = root / "origin.git"
            checkout = root / "checkout"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(bare), str(checkout)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(checkout), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(checkout), "config", "user.email", "test@example.test"], check=True)
            (checkout / "seed.txt").write_text("catalog", encoding="utf-8")
            subprocess.run(["git", "-C", str(checkout), "add", "seed.txt"], check=True)
            subprocess.run(["git", "-C", str(checkout), "commit", "-m", "seed"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(checkout), "branch", "-M", "catalog"], check=True)
            subprocess.run(["git", "-C", str(checkout), "push", "origin", "catalog"], check=True, capture_output=True)
            with patch.object(sync_marketplace, "REPO_ROOT", checkout), patch.dict(
                sync_marketplace.TRANSLATION_CACHE, {"source-hash": "可恢复译文"}, clear=True
            ):
                sync_marketplace._persist_translation_checkpoint()
                sync_marketplace._persist_translation_checkpoint()
            payload = subprocess.check_output(["git", f"--git-dir={bare}", "show", "catalog:translation-cache.json.gz"])
            self.assertEqual(json.loads(gzip.decompress(payload)), {"source-hash": "可恢复译文"})
            commit_count = subprocess.check_output(
                ["git", f"--git-dir={bare}", "rev-list", "--count", "catalog"], text=True
            ).strip()
            self.assertEqual(commit_count, "2")

    def test_final_catalog_checkpoint_writer_preserves_cache_contents(self):
        sync_marketplace.TRANSLATION_CACHE["source-hash"] = "可恢复译文"
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "translation-cache.json.gz"
            sync_marketplace.write_translation_checkpoint(path)
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), {"source-hash": "可恢复译文"})

    def test_translation_checkpoint_compression_is_deterministic(self):
        sync_marketplace.TRANSLATION_CACHE["source-hash"] = "可恢复译文"
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "translation-cache.json.gz"
            sync_marketplace.write_translation_checkpoint(path)
            first = path.read_bytes()
            sync_marketplace.write_translation_checkpoint(path)
            self.assertEqual(path.read_bytes(), first)

    def test_translation_summary_separates_circuit_deferred_from_failed(self):
        result = sync_marketplace.TranslationBatchResult(["English source"], deferred_count=1)
        with patch.object(sync_marketplace, "API_KEY", "test-key"), \
             patch.object(sync_marketplace, "TRANSLATION_WORKERS", 1), \
             patch.object(sync_marketplace, "_translate_batch", return_value=result), \
             patch.object(sync_marketplace, "safe_log") as safe_log:
            self.assertEqual(sync_marketplace.translate_texts(["English source"], "test descriptions"), ["English source"])
        self.assertIn(
            "Translation incomplete: 0 failed after retries, 1 deferred by circuit/fallback budget, 0 deferred by per-run limit",
            [call.args[0] for call in safe_log.call_args_list],
        )

    def test_mcp_translation_includes_localized_name_and_description(self):
        servers = {
            "academic-research": {
                "name_en": "Academic Research Intelligence MCP",
                "description_en": "Academic paper search and citation analysis.",
            }
        }
        with patch.object(sync_marketplace, "API_KEY", "test-key"), patch.object(
            sync_marketplace,
            "translate_texts",
            side_effect=[["学术论文搜索与引文分析。"], ["学术研究智能 MCP"]],
        ) as translate:
            localized = sync_marketplace.translate_mcp_fields(servers, {})
        self.assertEqual(localized["academic-research"], {
            "name": "学术研究智能 MCP",
            "description": "学术论文搜索与引文分析。",
        })
        self.assertEqual(translate.call_args_list, [
            call(["Academic paper search and citation analysis."], "MCP descriptions"),
            call(["Academic Research Intelligence MCP"], "MCP names", names=True),
        ])

    def test_mcp_repository_identifier_name_is_not_retried_as_prose(self):
        servers = {"origin": {"name_en": "7xuanlu/origin", "description_en": "A useful MCP server."}}
        with patch.object(sync_marketplace, "API_KEY", "test-key"), patch.object(
            sync_marketplace, "translate_texts", return_value=["一个有用的 MCP 服务。"]
        ) as translate:
            localized = sync_marketplace.translate_mcp_fields(servers, {})
        self.assertEqual(localized["origin"], {"name": "7xuanlu/origin", "description": "一个有用的 MCP 服务。"})
        translate.assert_called_once_with(["A useful MCP server."], "MCP descriptions")

    def test_compacted_previous_mcp_reuses_chinese_fields_without_translation_requests(self):
        previous = {"brand": {"name": "示例品牌", "description": "功能说明", "detail": {"i18n": {
            "en": {"name": "Example Brand", "description": "Feature description"}, "zh": {}
        }}}}
        servers = {"brand": {"name_en": "Example Brand", "description_en": "Feature description"}}
        with patch.object(sync_marketplace, "API_KEY", "test-key"), patch.object(sync_marketplace, "translate_texts") as translate:
            result = sync_marketplace.translate_mcp_fields(servers, previous)
        self.assertEqual(result, {"brand": {"name": "示例品牌", "description": "功能说明"}})
        translate.assert_not_called()

    def test_mcp_record_uses_chinese_name_and_description_for_default_display(self):
        discovery = {
            "name_en": "Academic Research Intelligence MCP",
            "description_en": "Academic paper search and citation analysis.",
            "version": "1.0.0",
            "identity": "registry:academic-research",
            "aliasIdentity": "academic-research",
            "repository": "https://github.com/example/academic-research",
            "sources": ["official-mcp-registry"],
            "registryName": "io.github.example/academic-research",
            "registry": {},
        }
        mcp = {
            "slug": "academic-research",
            "name": discovery["name_en"],
            "description": discovery["description_en"],
            "discovery": discovery,
        }
        with patch.object(sync_marketplace, "REPO_ROOT", Path(__file__).resolve().parents[1]):
            record = sync_marketplace.write_mcp_record(mcp, {}, {
                "academic-research": {
                    "name": "学术研究智能 MCP",
                    "description": "学术论文搜索与引文分析。",
                }
            }, {})
        self.assertEqual(record["name"], "学术研究智能 MCP")
        self.assertEqual(record["description"], "学术论文搜索与引文分析。")
        self.assertEqual(record["detail"]["i18n"]["en"]["name"], "Academic Research Intelligence MCP")

    def test_translation_batch_falls_back_to_single_item_requests_when_json_is_invalid(self):
        with patch.object(sync_marketplace, "_request_translation", return_value="not json"), patch.object(
            sync_marketplace, "translate_to_chinese", side_effect=["第一条译文", "第二条译文"]
        ) as translate:
            result = sync_marketplace._translate_batch(["First description", "Second description"])
        self.assertEqual(result, ["第一条译文", "第二条译文"])
        self.assertEqual(translate.call_count, 2)

    def test_mcp_package_update_pins_runtime_and_bumps_config_version(self):
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "mcps"
            mcp = {
                "slug": "git", "name": "Git 仓库工具", "category": "Development",
                "tags": ["Git", "MCP"], "description": "Git 服务",
                "upstream": {
                    "path": "src/git", "package": "mcp-server-git",
                    "package_version": "0.6.2", "description_en": "A Git MCP server",
                    "server": {"type": "stdio", "command": "uvx", "args": ["mcp-server-git==0.6.2"]},
                },
            }
            with patch.object(sync_marketplace, "MCPS_DEST_DIR", destination):
                first = sync_marketplace.write_mcp_record(mcp, {}, {"git": "Git 服务"})
                config = json.loads((destination / "git" / "mcp.json").read_text(encoding="utf-8"))
                self.assertEqual(config["server"]["args"], ["mcp-server-git==0.6.2"])

                updated = dict(mcp)
                updated["upstream"] = {**mcp["upstream"], "package_version": "0.6.3",
                    "server": {"type": "stdio", "command": "uvx", "args": ["mcp-server-git==0.6.3"]}}
                second = sync_marketplace.write_mcp_record(updated, {"git": first}, {"git": "Git 服务"})
            self.assertEqual(first["configVersion"], 1)
            self.assertEqual(second["configVersion"], 2)
            self.assertEqual(second["version"], "0.6.3")
            self.assertEqual(second["source"]["repository"], "modelcontextprotocol/servers")

    def test_unreviewed_mcp_has_automatic_browsing_hints_but_is_not_installable(self):
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "mcps"
            candidate = {
                "identity": "github:example/blender-mcp",
                "name_en": "Blender MCP",
                "description_en": "Control Blender models with an MCP server",
                "version": "1.0.0",
                "repository": "https://github.com/example/blender-mcp",
                "sources": ["TensorBlock", "punkpeye"],
                "runtimeMode": "stdio",
                "authentication": "unknown",
                "registryName": "io.github.example/blender-mcp",
            }
            with patch.object(sync_marketplace, "MCPS_DEST_DIR", destination):
                record = sync_marketplace.write_mcp_record({
                    "slug": "blender-mcp",
                    "name": "Blender MCP",
                    "description": candidate["description_en"],
                    "discovery": candidate,
                }, {}, {})
            self.assertEqual(record["type"], "mcp")
            self.assertEqual(record["category"], "cad-3d")
            self.assertEqual(record["tags"], ["3d-modeling", "blender"])
            self.assertEqual(record["mcpMetadata"], {
                "runtimeMode": "stdio", "platforms": ["unknown"],
                "permissionScopes": ["unknown"], "authentication": "unknown",
                "publisherType": "unknown", "installable": False,
            })
            self.assertEqual(record["icon"], "")
            self.assertEqual(record["classificationSource"], "automatic")
            self.assertEqual(record["source"]["path"], "mcps/discovery")
            self.assertFalse(destination.exists())
            self.assertEqual(
                sync_marketplace.suggest_mcp_classification("Blender MCP", candidate["description_en"])["category"],
                "cad-3d",
            )

    def test_mcp_discovery_merges_sources_without_collapsing_distinct_servers_in_one_repo(self):
        registry = {
            "servers": [
                {"server": {"name": "io.github.foo/demo-mcp", "title": "Demo MCP", "description": "Demo", "version": "1.0.0", "repository": {"url": "https://github.com/foo/demo-mcp"}}, "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}}},
                {"server": {"name": "io.github.foo/demo-mcp/extra", "title": "Extra MCP", "description": "Extra", "version": "1.0.0", "repository": {"url": "https://github.com/foo/demo-mcp"}}, "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}}},
            ],
            "metadata": {},
        }
        hq = [{"name": "Demo MCP", "url": "https://github.com/foo/demo-mcp", "description": "Demo from HQ"}]
        tensor = [{"name": "Demo MCP", "description": "Demo from TensorBlock", "links": {"repo": "https://github.com/foo/demo-mcp"}}]
        with patch.object(sync_marketplace, "fetch_json", side_effect=[registry, hq, tensor]), patch.object(
            sync_marketplace, "fetch_text", return_value="- [Demo MCP](https://github.com/foo/demo-mcp) - Punkpeye entry"
        ):
            candidates = sync_marketplace.collect_mcp_candidates()
        demo = next(item for item in candidates if item["name_en"] == "Demo MCP")
        self.assertEqual(set(demo["sources"]), {"official-mcp-registry", "mcpHQ", "TensorBlock", "punkpeye"})
        self.assertEqual(len(candidates), 2)

    def test_unavailable_community_feed_preserves_previous_entries_and_continues(self):
        registry = {"servers": [], "metadata": {}}
        tensor = [{"id": "new-server", "name": "Tensor Server", "description": "New entry", "links": {"repo": "https://github.com/tensor/server"}}]
        previous = {
            "old-server": {
                "type": "mcp",
                "slug": "old-server",
                "name": "Old Server",
                "description": "旧条目",
                "version": "1.2.0",
                "license": "MIT",
                "author": "Old Publisher",
                "mcpMetadata": {"runtimeMode": "stdio", "authentication": "api-key"},
                "detail": {"i18n": {"en": {"name": "Old Server", "description": "Previous description"}}},
                "source": {
                    "repository": "https://github.com/old/server",
                    "catalogIdentity": "old/server::old-server",
                    "upstreamSources": ["mcpHQ"],
                },
            },
        }
        with patch.object(
            sync_marketplace,
            "fetch_json",
            side_effect=[registry, sync_marketplace.urllib.error.URLError("DNS unavailable"), tensor],
        ), patch.object(
            sync_marketplace,
            "fetch_text",
            return_value="- [Punk Server](https://github.com/punk/server) - Another entry",
        ):
            candidates = sync_marketplace.collect_mcp_candidates(previous)

        by_name = {candidate["name_en"]: candidate for candidate in candidates}
        self.assertIn("Old Server", by_name)
        self.assertEqual(by_name["Old Server"]["sources"], ["mcpHQ"])
        self.assertIn("Tensor Server", by_name)
        self.assertIn("Punk Server", by_name)

    def test_registry_sync_uses_updated_since_watermark_after_bootstrap(self):
        response = {"servers": [], "metadata": {}}
        previous = {"mcp-one": {"type": "mcp", "source": {"registryUpdatedAt": "2026-10-01T12:00:00Z"}}}
        with patch.object(sync_marketplace, "fetch_json", return_value=response) as fetch:
            self.assertEqual(sync_marketplace.registry_servers(previous), [])
        requested_url = fetch.call_args.args[0]
        self.assertIn("version=latest", requested_url)
        self.assertIn("updated_since=2026-10-01T11%3A55%3A00.000Z", requested_url)

    def test_discovery_links_require_https_without_embedded_credentials(self):
        self.assertEqual(sync_marketplace.safe_https_url("https://github.com/example/server"), "https://github.com/example/server")
        self.assertEqual(sync_marketplace.safe_https_url("http://example.com/server"), "")
        self.assertEqual(sync_marketplace.safe_https_url("https://user:token@example.com/server"), "")

    def test_registry_deleted_entry_is_removed_unless_another_feed_still_lists_it(self):
        previous = {
            "demo-mcp": {
                "type": "mcp", "slug": "demo-mcp", "name": "Demo MCP", "description": "Demo",
                "version": "1.0.0", "license": "", "author": "",
                "mcpMetadata": {"runtimeMode": "stdio", "authentication": "unknown"},
                "detail": {"i18n": {"en": {"name": "Demo MCP", "description": "Demo"}}},
                "source": {"registryName": "io.github.example/demo-mcp", "registryUpdatedAt": "2026-10-01T12:00:00Z"},
            },
        }
        deleted = {
            "servers": [{"server": {"name": "io.github.example/demo-mcp", "title": "Demo MCP", "version": "1.0.0"},
                         "_meta": {"io.modelcontextprotocol.registry/official": {"status": "deleted", "updatedAt": "2026-10-03T12:00:00Z"}}}],
            "metadata": {},
        }
        with patch.object(sync_marketplace, "fetch_json", side_effect=[deleted, [], []]), patch.object(
            sync_marketplace, "fetch_text", return_value=""
        ):
            self.assertEqual(sync_marketplace.collect_mcp_candidates(previous), [])

    def test_automatic_mcp_classification_prefers_title_and_respects_word_boundaries(self):
        classify = sync_marketplace.suggest_mcp_classification
        self.assertEqual(classify("GitHub MCP", "Search for Blender images")["category"], "developer-tools")
        self.assertEqual(classify("Digital bridge", "Connect ordinary services"), {"category": "uncategorized", "tags": []})
        self.assertNotIn("git", classify("Code assistant", "Help with code")["tags"])

    def test_reviewed_category_overrides_automatic_hints_without_approving_installation(self):
        item = {"slug": "blender-sample", "name": "Blender MCP", "description": "Control Blender"}
        record = sync_marketplace.write_mcp_record(item, {}, {}, {"blender-sample": {"category": "developer-tools", "tags": ["developer-tools"], "installable": False}})
        self.assertEqual(record["category"], "developer-tools")
        self.assertEqual(record["classificationSource"], "maintainer")
        self.assertFalse(record["mcpMetadata"]["installable"])

    def test_discovery_distribution_is_independently_verifiable_and_respects_utf8_byte_limits(self):
        with tempfile.TemporaryDirectory() as temp:
            records = [sync_marketplace.write_mcp_record({"slug": f"blender-{i}", "name": "Blender", "description": "中文建模" * 30}, {}, {}, {}) for i in range(5)]
            manifest = {"marketplaceVersion": "1", "discoveryVersion": "2026.10.4", "discoveryAbilities": records}
            with patch.object(sync_marketplace, "DISCOVERY_SHARD_ITEMS", 2), patch.object(sync_marketplace, "DISCOVERY_SHARD_BYTES", 3000):
                index = sync_marketplace.build_discovery_distribution(manifest, Path(temp))
            loaded = []
            for shard in index["shards"]:
                body = (Path(temp) / shard["path"]).read_bytes()
                self.assertEqual(hashlib.sha256(body).hexdigest(), shard["sha256"])
                self.assertEqual(len(body), shard["sizeBytes"])
                self.assertLessEqual(len(body), 3000)
                payload = json.loads(body)
                self.assertEqual(payload["catalogVersion"], index["catalogVersion"])
                self.assertEqual(len(payload["abilities"]), shard["count"])
                self.assertLessEqual(shard["count"], 2)
                loaded.extend(payload["abilities"])
            self.assertEqual(index["recordCount"], 5)
            self.assertEqual(loaded, records)
            self.assertTrue(all(item["icon"] == "" and not item["mcpMetadata"]["installable"] for item in loaded))

    def test_discovery_capacity_pressure_omits_only_duplicate_chinese_detail_fields(self):
        record = sync_marketplace.write_mcp_record(
            {"slug": "capacity-sample", "name": "本地文件工具", "description": "管理本地文件。" * 80}, {}, {}, {}
        )
        record["detail"]["i18n"]["zh"]["content"] = "额外中文详情"
        record["detail"]["i18n"]["en"] = {"description": "English description"}
        raw = json.dumps({"schemaVersion": 1, "catalogVersion": "1", "category": record["category"], "abilities": [record]},
                         ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        compact = json.loads(json.dumps(record, ensure_ascii=False))
        for field in ("name", "description", "tags"):
            if compact["detail"]["i18n"]["zh"].get(field) == compact.get(field):
                compact["detail"]["i18n"]["zh"].pop(field, None)
        compact_size = len(json.dumps({"schemaVersion": 1, "catalogVersion": "1", "category": record["category"], "abilities": [compact]},
                                      ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLess(compact_size, len(raw))
        with tempfile.TemporaryDirectory() as temp:
            index = sync_marketplace.build_discovery_distribution(
                {"marketplaceVersion": "1", "discoveryVersion": "1", "discoveryAbilities": [record]}, Path(temp)
            )
            original_summary = json.loads((Path(temp) / index["searchShards"][0]["path"]).read_text())
        with tempfile.TemporaryDirectory() as temp, patch.object(sync_marketplace, "DISCOVERY_MAX_BYTES", compact_size):
            index = sync_marketplace.build_discovery_distribution(
                {"marketplaceVersion": "1", "discoveryVersion": "1", "discoveryAbilities": [record]}, Path(temp)
            )
            payload = json.loads((Path(temp) / index["shards"][0]["path"]).read_text())
            compacted_summary = json.loads((Path(temp) / index["searchShards"][0]["path"]).read_text())
        # Compaction must never introduce an empty locale override that masks the
        # Chinese top-level description. Both search presentations are identical.
        self.assertEqual(compacted_summary, original_summary)
        published = payload["abilities"][0]
        self.assertEqual(published["name"], record["name"])
        self.assertEqual(published["description"], record["description"])
        self.assertNotIn("name", published["detail"]["i18n"]["zh"])
        self.assertNotIn("description", published["detail"]["i18n"]["zh"])
        self.assertEqual(published["detail"]["i18n"]["zh"]["content"], "额外中文详情")
        self.assertEqual(published["detail"]["i18n"]["en"]["description"], "English description")

    def test_discovery_distribution_rejects_one_record_larger_than_a_shard(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(sync_marketplace, "DISCOVERY_SHARD_BYTES", 150):
            with self.assertRaisesRegex(ValueError, "too large"):
                sync_marketplace.build_discovery_distribution({"marketplaceVersion": "1", "discoveryVersion": "1", "discoveryAbilities": [{"slug": "huge", "category": "uncategorized", "description": "中" * 100}]}, Path(temp))


if __name__ == "__main__":
    unittest.main()
