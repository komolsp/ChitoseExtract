from datetime import datetime
from pathlib import Path
from contextlib import closing
from tempfile import TemporaryDirectory
import json
import os
import sqlite3
import subprocess

from ruamel.yaml import YAML


def check(condition, label):
    if not condition:
        raise AssertionError(label)


def exchange(exe, profile, requests):
    reply = subprocess.run([exe], input="".join(json.dumps(r) + "\n" for r in requests),
        encoding="utf-8", capture_output=True, timeout=30, creationflags=0x08000000,
        env=dict(os.environ, CHITOSE_GPUI_PROFILE=str(profile)))
    events = [json.loads(x) for x in reply.stdout.splitlines() if x.startswith("{")]
    check(reply.returncode == 0, "packaged backend return code")
    check(not any(e["kind"] == "error" for e in events), "packaged backend fatal error")
    return events


def require_success(events):
    errors = [(x.get("command"), x.get("error")) for x in events if x.get("error")]
    # Fixture values are synthetic, so error messages can be printed for debugging.
    check(not errors, errors)


def main():
    exe = Path(__file__).resolve().parent / "dist/chitose-engine/chitose-engine.exe"
    yaml = YAML()
    with TemporaryDirectory(prefix="chitose-editor-smoke-") as tmp:
        root = Path(tmp)
        profile = root / "profile"
        profile.mkdir()
        library, recycle, resource = [root / label for label in ("音声", "回收", "资源")]
        for path in (library, recycle, resource):
            path.mkdir()
        config_file = profile / "config.yaml"
        with config_file.open("w", encoding="utf-8") as file:
            file.write("# smoke comment\n")
            yaml.dump({
                "path": dict(output=library.as_posix(), recycle=recycle.as_posix(),
                             resource=resource.as_posix()),
                "audio_convert": {"source_extensions": [".wav"]},
                "max_thread": 9,
                "seven_z_mmt": 4,
                "filter": {"keyword": ["chitose_only_fixture_pattern"]},
                "renamer": {"renamer_template": "[rjcode] work_name",
                            "renamer_rjcode_display_locales": ["zh_cn", "ja_jp"]},
            }, file)
        original_pw = [{"password":"fixture-alpha","add_date":"2025-03-10","hit_count":7,"last_hit_date":"2026-01-01"}]
        initial = exchange(exe, profile, [
            {"command":"save_passwords","rows":original_pw},
            {"command":"load_passwords"}, {"command":"load_settings"},
        ])
        require_success(initial)
        check(next(e for e in initial if e["kind"]=="passwords")["rows"] == original_pw,
              "password history round trip")
        settings = next(e["data"] for e in initial if e["kind"]=="settings")
        fields = {f["key"]: (str(f["value"]) if f["kind"]=="number" else f["value"])
                  for f in settings["fields"]}
        check({"paths": len([k for k in fields if k.endswith("_path")]),
               "workflow": len([k for k in fields if k.startswith("workflow_steps.")])}
              == {"paths":3,"workflow":8}, "full field inventory")
        check(not {"max_thread", "seven_z_mmt"} & fields.keys(), "no unzip thread controls")
        check(fields["flatten_wrappers"] is True,
              "legacy folder layout defaults")
        fields.update(flatten_wrappers=False)
        fields.update({"workflow_steps.tag_audio":True, "flac_compression":"8",
                       "scraper_locale":"ja_jp", "scraper_http_proxy":"",
                       "subtitle_sources":["srt"], "lyrics_target":"vtt", "subtitle_recycle_source":True,
                       "subtitle_script":"s2t", "subtitle_format_enabled":False, "subtitle_script_enabled":True,
                       "subtitle_convert_text":False, "subtitle_convert_name":True})
        check(not {"subtitle_keep_format", "subtitle_convert_audio_name", "subtitle_convert_title"} & fields.keys(),
              "old subtitle controls removed")
        template=settings["template"]
        enabled = [(field["key"], field["brackets"]) for field in template if field["enabled"]]
        check(enabled == [("rjcode_ja_jp", "square"), ("rjcode_zh_cn", "square"), ("work_name", "none")],
              "legacy locale group expanded in filename order")
        template.insert(0, template.pop(2))
        legacy_save = exchange(exe, profile, [
            {"command":"preview","template":template,"revision":40},
            {"command":"save_settings","values":{},"template":template},
        ])
        require_success(legacy_save)
        legacy_preview = next(e for e in legacy_save if e["kind"] == "preview")
        check(legacy_preview["text"].endswith("[RJ363095][RJ363096]"), "legacy group preview")
        retained = yaml.load(config_file.read_text(encoding="utf-8"))["renamer"]
        check(retained["renamer_template"] == "work_name [rjcode]"
              and retained["renamer_rjcode_display_locales"] == ["zh_cn", "ja_jp"],
              "unrelated template edit preserves legacy RJ fallback")

        template[2]["brackets"] = "round"
        traditional = next(field for field in template if field["key"] == "rjcode_zh_tw")
        traditional["enabled"] = True
        traditional["brackets"] = "square"
        template.remove(traditional)
        template.insert(1, traditional)
        edited=[{"password":"fixture-new","add_date":"","hit_count":0,"last_hit_date":""},
                dict(original_pw[0], password="fixture-alpha-edited")]
        updated=exchange(exe,profile,[
            {"command":"preview","template":template,"revision":41},
            {"command":"save_settings","values":fields,"template":template},
            {"command":"save_passwords","rows":edited},
            {"command":"load_settings"},{"command":"load_passwords"},
        ])
        require_success(updated)
        preview=next(e for e in updated if e["kind"]=="preview")
        check(preview["revision"] == 41 and preview["text"].endswith("[RJ363097][RJ363095](RJ363096)"),
              "locale template preview")
        saved_path=config_file.read_text(encoding="utf-8")
        saved=yaml.load(saved_path)
        check("# smoke comment" in saved_path and "chitose_only_fixture_pattern" in saved["filter"]["keyword"]
              and saved["audio_convert"]["source_extensions"]==[".wav"]
              and saved["max_thread"]==9 and saved["seven_z_mmt"]==4, "preserve comments and advanced YAML")
        check(saved["workflow_steps"]["tag_audio"] is True
              and saved["renamer"]["renamer_template"] == "work_name [rjcode_zh_tw][rjcode_ja_jp](rjcode_zh_cn)"
              and saved["renamer"]["renamer_rjcode_display_locales"] == [], "settings persisted")
        reloaded_settings = next(e["data"] for e in updated if e["kind"] == "settings")
        reloaded_fields = {field["key"]: field for field in reloaded_settings["fields"]}
        check(reloaded_fields["flatten_wrappers"]["value"] is False, "folder settings round trip")
        check(all(reloaded_fields[key]["value"] == fields[key] for key in
                  fields if key.startswith("subtitle_") or key == "lyrics_target"), "subtitle settings round trip")
        check(reloaded_fields["workflow_steps.convert_lyrics"]["label"] == "字幕转换", "renamed workflow step")
        reloaded = reloaded_settings["template"]
        check([(f["key"], f["brackets"]) for f in reloaded if f["enabled"]]
              == [("work_name", "none"), ("rjcode_zh_tw", "square"), ("rjcode_ja_jp", "square"),
                  ("rjcode_zh_cn", "round")], "locale order and brackets reload")
        password_rows=next(e for e in updated if e["kind"]=="passwords")["rows"]
        added_at = datetime.strptime(password_rows[0]["add_date"], "%Y-%m-%d %H:%M")
        check(password_rows[0]["password"]=="fixture-new" and added_at.date()==datetime.now().date()
              and password_rows[1]==edited[1], "ordering, minute precision and legacy metadata")
        invalid=exchange(exe,profile,[
            {"command":"save_settings","values":dict(fields,flac_compression="13"),"template":None},
        ])
        check(any(e.get("error") for e in invalid), "invalid settings rejected")
        check(config_file.read_text(encoding="utf-8")==saved_path, "validation left previous configuration intact")
        legacy=root/"legacy"
        (legacy/"dlrenamer").mkdir(parents=True)
        (legacy/"config.yaml").write_text(saved_path.replace("max_thread: 9","max_thread: 4"),encoding="utf-8")
        (legacy/"password.txt").write_text("legacy-password\t2024-05-01\t3\t2025-04-01\n",encoding="utf-8")
        with closing(sqlite3.connect(legacy/"dlrenamer/cache.db")) as db:
            db.execute("CREATE TABLE verification (value TEXT)")
            db.execute("INSERT INTO verification VALUES ('legacy')")
            db.commit()
        imported=exchange(exe,profile,[{"command":"import_legacy","path":str(legacy)},{"command":"load_passwords"}])
        require_success(imported)
        check(next(e for e in imported if e["kind"]=="passwords")["rows"][0]["hit_count"]==3, "legacy imported")
        backups=list((profile/"profile-backups").glob("*/config.yaml"))
        check(len(backups)==1 and backups[0].read_text(encoding="utf-8")==saved_path, "backup created before import")
        with closing(sqlite3.connect(profile/"dlrenamer/cache.db")) as db:
            check(db.execute("SELECT value FROM verification").fetchone()[0]=="legacy", "SQLite copied consistently")
        check("legacy-password" in (legacy/"password.txt").read_text(encoding="utf-8"), "legacy left intact")
    print("PACKAGED_SETTINGS_PASSWORDS_PREVIEW_IMPORT_OK")


if __name__=="__main__":
    main()
