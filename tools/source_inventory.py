"""列出拟移交独立源码仓库的候选文件与摘要。只读，不复制、不发布。"""
from hashlib import sha256
import json
import stat

if __package__:
    from . import release_check as release
else:
    import release_check as release


# 运行白名单与源码附加项分开，后者永不自动进入运行包。
SOURCE_ONLY = frozenset({
    "tests/corpus.py", "tests/corpus_v14.py", "tests/test_memory_validity.py", "tools/bench_memory_v14.py",
    ".gitignore", "desktop/README.md", "desktop/Window.cs", "desktop/Shortcuts.cs", "desktop/Setup.cs",
    "desktop/Layout.cs", "desktop/Shim.cs", "desktop/McpShim.cs", "desktop/Updater.cs",
    "tools/source_inventory.py", "tools/build_desktop.py", "tools/build_pet.py", "tools/release_check.py", "tools/audit_desktop.py",
    "tools/render_icon.ps1", "tools/probe_packaged_mcp.py", "tools/probe_desktop.ps1",
    "tools/probe_shortcuts.ps1", "tools/probe_release_link.ps1",
    "tests/__init__.py", "tests/common.py", "tests/test_mcp.py", "tests/test_release_check.py",
    "tests/test_crash.py", "tools/bench_mcp_startup.py", "tests/test_wave5_prompts.py",
    "tests/test_skills_v14.py", "tests/test_skill_validation.py",
    "tests/test_brand_platforms.py", "tests/test_pet_release.py", "tests/test_pet_stage.py",
    "tests/test_optional_pet_core.py", "tests/test_shared_host_readers.py",
    "tests/test_pet_component_release.py", "tests/test_pet_lifecycle.py", "tests/test_pet_updates.py",
    "tests/test_pet_provider_lifecycle.py", "tests/pet_provider_codex_agy_cases.py",
    "tests/test_roundtable_store.py", "tests/test_roundtable_web_mcp.py",
    "tests/test_desktop_updater.py", "tests/test_updates.py", "tests/test_web_and_platforms.py",
    "tests/test_interfaces.py", "tests/test_migration.py", "tests/test_v5_migration.py", "tests/test_v11_quality_gates.py",
    "tests/test_wave1_regressions.py", "tests/test_wave3_web.py", "tests/test_wave6_cockpit.py",
    "tests/test_archive_m1.py", "tests/test_v12_m2.py", "tests/test_dreaming_m2.py",
    "tests/test_about_m2.py", "tests/test_title_m2.py", "tests/test_v12_m3.py",
    "tests/test_m3_models.py", "tests/test_m3_patrols.py", "tests/test_m3_rules.py",
    "tests/test_v12_m4.py", "tests/test_v12_m5.py",
    "tests/test_steward_core.py", "tests/test_steward_changes.py", "tests/test_retention.py",
    "tests/test_roundtable_clipboard.py",
    "tests/test_v13_r0.py", "tests/test_v13_r1.py", "tests/test_v13_phase3.py", "tests/test_v13_writeback.py",
    "tests/test_v131_batch1.py", "tests/test_v131_batch2.py", "tests/test_v132_hotfix.py",
    "tests/test_v133_ux.py",
    "tests/test_v145_batch0_compat.py", "tests/test_v145_batch1_validity.py",
    "tests/test_v145_batch2_provenance.py", "tests/test_v145_batch3_long_window.py",
    "tests/test_v145_batch4_ideas.py", "tests/test_v145_batch5_steward_ideas.py",
    "tests/test_v145_batch6_web_ideas.py", "tests/test_v145_batch7_integration.py",
    "tests/worktree/sitecustomize.py", "tools/bench_v145_rc.py", "tests/test_v145_batch8_rc.py",
    "tests/test_v145_knowledge_recheck.py", "tests/test_v145_rc_review.py",
    "tests/test_v146_batch1_recovery.py", "tests/test_v146_batch2_steward.py",
    "tests/test_v146_batch3a_usability.py", "tests/test_v146_batch3b_web_and_misc.py",
    "tools/bench_dreaming_v14.py",
    "tests/test_cloud.py", "tests/test_cloud_web.py", "tests/test_v4_migration.py",
    "desktop/app.manifest", "desktop/DpiForm.cs", "tools/probe_dpi.ps1",
})


def inventory():
    files, findings = {}, {}
    for name in sorted(release.FILES | SOURCE_ONLY):
        path = release.ROOT / name
        for part in (path, path.parent):
            if part.is_symlink() or part.is_junction():
                raise ValueError(f"路径重定向 {name}")
        if path.resolve(strict=True) != path:
            raise ValueError(f"路径不符 {name}")
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > release._MAX
                or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError(f"文件属性异常 {name}")
        data = path.read_bytes()
        try:
            release._inspect(name, data)
        except ValueError as exc:
            findings[name] = str(exc)
        files[name] = sha256(data).hexdigest()
    return dict(public_ready=False, runtime_files=len(release.FILES), source_only=sorted(SOURCE_ONLY),
                findings=findings, files=files)


if __name__ == "__main__":
    print(json.dumps(inventory(), ensure_ascii=False, indent=2))
