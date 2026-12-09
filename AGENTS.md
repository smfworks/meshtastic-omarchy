# AGENTS.md

Rules for anyone (human or agent) changing this repo. When a mistake shows up twice, or once as a
High/Medium review finding, fix it at the highest level that works: architecture, then types, then
a lint/CI check whose message names the fix, then a behaviour test that fails on the real mistake.
Docs come last. Add a row below in the same change.

## Rule table

| Rule | Enforced by | Proven by |
| --- | --- | --- |
| mtxd stays up with no radio; Send is disabled, AI still works, the UI never shows a raw "failed to fetch" | `Service.run` retries with backoff and wakes on new serial devices; `_require_radio()` runs before any peer lookup; `setRadioOnline`, an always-listed scratch pad and `describeRequestError` in the web UI | `test_service_stays_up_when_radio_is_missing`, `test_ai_draft_works_when_radio_is_offline`, `test_scratch_pad_drafts_with_no_radio_and_no_channels`, `test_failed_to_fetch_is_named_as_daemon_down` |
| Discovery never sets DTR/RTS itself and opens a port exactly as the meshtastic library does (HUPCL cleared, exclusive); only a confirmed flash job or an explicit Detect resets a board, through esptool | `discovery.open_like_meshtastic`; there is no DTR/RTS call anywhere in `src/` | `test_connect_does_not_toggle_dtr_or_rts` |
| Discovery leaves ports it does not own alone: ports held by another program (for example mcxd) and `radio.ignore_ports` are never opened or written | `/proc/*/fd` scan in `discovery.ports_in_use`, ignore list checked first; `mtx ports` reports without opening | `test_port_held_by_another_program_is_skipped_untouched`, `test_ignored_port_is_skipped_and_next_one_found`, `test_ports_opens_nothing` |
| A device is a Meshtastic node only if it answers the stream handshake; other firmware (MeshCore, debug consoles) is not taken over | `discovery.probe` requires a framed `FromRadio` with my_info, metadata or config_complete_id | `test_meshtastic_node_is_identified_by_handshake`, `test_meshcore_companion_is_not_mistaken_for_meshtastic`, `test_frames_are_found_between_debug_text` |
| Connecting, identifying and syncing the clock transmit nothing over RF | handshake is local; clock sync is a local admin message | `test_connect_reads_node_db_config_and_channels_without_transmitting`, `test_clock_sync_is_a_local_admin_message` |
| The library's own response helpers (which print or exit the process) are never used; timeouts and NAKs become `RadioError` | requests go through `sendData` with our own futures | `test_request_timeout_and_nak_are_errors_not_exits`, `test_connect_fails_cleanly_when_nothing_answers` |
| The bot never transmits on the primary channel (index 0), a PRIMARY-role channel, a public name, or a channel with no key, the default key or a simple key | `lora.channel_is_public`, config validation, `Bot.decide`, re-check in `Service.send_text(source="bot")` | `test_never_answers_public_channel_even_if_allowlisted`, `test_never_answers_channel_index_zero_even_if_marked_private`, `test_bot_can_never_send_on_public_channel`, `test_public_channel_cannot_be_allowlisted`, `test_end_to_end_primary_channel_stays_silent`, `test_secondary_with_default_key_is_public` |
| The bot answers only allowlisted node ids (exact `!xxxxxxxx`) and channels; off by default | `BotConfig.enabled = False`, `NODE_ID_RE`, `Bot.decide` | `test_allowlist_is_exact_node_id`, `test_bot_contacts_must_be_node_ids`, `test_defaults_are_safe`, `test_ignores_contacts_not_on_allowlist` |
| Bot replies carry `[ai]`; tagged messages and the node's own messages are never answered | `clean_model_output(tag=...)`, `Service.send_text` refuses untagged bot text, `Bot.decide` | `test_answers_allowlisted_dm_with_tag`, `test_never_answers_ai_tagged_messages`, `test_never_answers_itself`, `test_bot_messages_must_carry_tag` |
| Bot airtime ≤ 1% of the last hour, counting all TX (our own estimate floored to the firmware's `airUtilTx`) | `AirtimeGovernor.reconcile`, `airtime_fraction` capped at 0.01 | `test_governor_reconcile_floors_to_firmware_air_util`, `test_firmware_traffic_eats_the_bot_budget`, `test_airtime_budget_blocks_replies`, `test_bot_airtime_share_capped_at_one_percent` |
| ACK status follows Meshtastic semantics: destination ACK = delivered, own-node/broadcast ACK = relayed, NAK = failed with reason, nothing in 180 s = no ack | `service.ack_status` | `test_ack_status_rules`, `test_late_ack_and_implicit_ack`, `test_nak_marks_failure_with_reason`, `test_dm_is_acked_by_destination` |
| Mesh text is untrusted: fenced in prompts, rendered as text | `ai/sanitize.fence`, DOM `textContent` only, QML `Text.PlainText` | `test_prompt_fences_untrusted_text`, `test_no_html_injection_sinks_in_app`, `test_plugin_runs_mtx_by_absolute_path_and_plain_text` |
| AI calls only to 127.0.0.1 over HTTP and never transmit; refused at ≥85 °C GPU or <12.4 GB free memory | `Config.validate`, `ai/resources.refusal`; Assist returns text only | `test_model_endpoint_must_be_local_http`, `test_refuses_when_gpu_hot`, `test_refuses_when_memory_low` |
| Web API on loopback only, token + Host/Origin checks; no token in URLs | `Config.validate`, `WebApp.guard`, one-time login codes | `test_requires_token`, `test_rejects_foreign_host_and_origin`, `test_login_code_is_single_use`, `test_web_must_bind_loopback` |
| Anything that transmits needs an explicit step: public-channel posts need `confirm_public`, node requests need a confirm dialog or `--yes` | `/api/send` `confirm_public`, CLI `--confirm-public`/`--yes` | `test_public_channel_send_needs_confirmation`, `test_send_resolves_names_and_guards_public`, `test_node_requests_need_yes` |
| Node ids in URLs are validated (`^![0-9a-f]{8}$`) | `WebApp._node` | `test_bad_node_id_and_request_kind` |
| Map download never takes free space under the floor (50 GB default) | estimate + floor check per chunk, watcher kills extract | `test_download_stops_before_crossing_disk_floor` |
| Nothing is written to a board without a reviewed plan and its exact typed phrase; a plan runs once and expires in 15 minutes; no request can add esptool arguments | `Flasher.start_flash`, `Plan.confirm_phrase`, argv built only by `plan.esptool_*_args` | `test_full_flash_backs_up_releases_the_radio_writes_verifies_and_logs`, `test_upload_plan_and_run_over_the_api`, `test_plan_expiry_is_enforced` |
| Flash never opens a port in `flash.protected_ports` or one another program holds (named in the error); Detect resets a board, so it runs only when asked | `Flasher._serial`, `devices.holders`, `make_plan` | `test_protected_port_is_never_opened`, `test_port_held_by_another_program_is_refused_and_named`, `test_devices_identify_bridges_and_name_who_holds_a_port` |
| The daemon releases the radio for a flash job and resumes it afterwards, also when the job fails | `Service.radio_released`, `Service._park`, lease around every esptool run | `test_service_hands_the_port_over_and_reconnects`, `test_failed_or_unverified_writes_fail_the_job` |
| A build for another chip or board family is refused; esptool always gets `--chip` | `make_plan`, `Flasher.detect` | `test_plans_refuse_unsafe_or_mismatched_flashes`, `test_detect_reads_the_chip_and_blocks_a_mismatched_build`, `test_uf2_plan_needs_the_drive_or_an_explicit_bootloader_touch` |
| A flash succeeds only when every write is verified on the chip (esptool hash) or the UF2 drive ejects | `Flasher._flash_esp`, `Flasher._flash_uf2` | `test_failed_or_unverified_writes_fail_the_job`, `test_uf2_install_copies_to_the_drive_and_waits_for_it_to_eject`, `test_uf2_drive_that_stays_mounted_is_reported` |
| Library builds carry sha256 sidecars and are re-hashed before flashing; official files must match the release's md5 | `Library.add`, `Library.verify` | `test_library_stores_builds_with_sha256_sidecars_and_detects_tampering`, `test_a_tampered_build_is_refused_before_anything_runs`, `test_library_refuses_wrong_md5_wrong_chip_and_files_outside_scratch` |
| Firmware paths stay inside the library: ids, log names, upload names and archive members are validated, symlinks resolved; the client never sends a path | `Library._inside`, `BUILD_ID_RE`, `LOG_NAME_RE`, `Catalog._extract`, multipart upload | `test_build_ids_and_log_names_cannot_leave_the_library`, `test_symlinked_build_dir_cannot_point_outside`, `test_api_refuses_traversal_and_oversized_json`, `test_archive_members_with_paths_are_refused`, `test_import_recognises_files_by_contents_and_refuses_bad_names` |
| Downloads only from GitHub release hosts over HTTPS, every redirect hop checked, sha256 verified, a failed download removes only its own file | `fetch.check_url`, `Fetcher._follow`, `Fetcher.download` (O_EXCL) | `test_only_official_hosts_over_https`, `test_every_redirect_hop_is_checked`, `test_checksum_mismatch_removes_only_the_new_file`, `test_tampered_archive_is_refused_and_nothing_is_added` |
| Flashing works with no internet: the release list and board lists are cached, esptool is a dependency | `Catalog.cached`, `pyproject.toml` | `test_catalog_works_offline_from_its_cache` |
| Boards in one release archive share files (the OTA loader); each board is unpacked on its own (a real download collided) | `Catalog.download` per-board dirs | `test_catalog_downloads_verified_builds_with_offsets_from_the_partition_table` |
| A board being flashed is locked for the whole job (shared with MeshCore for Omarchy), and auto-discovery in both apps leaves a locked port alone | `flash.portlock.flash_lock`, `discovery.find_port` checks `is_flashing` | `test_flash_lock_is_exclusive_and_the_sibling_app_discovery_skips_the_port`, `test_full_flash_backs_up_releases_the_radio_writes_verifies_and_logs` |
| Delete only paths this code created and recorded: mkdtemp with a unique prefix, then that exact path; never a glob, never `/tmp` by pattern (a `rm -rf /tmp/tmp.*` once removed other programs' files) | `Library.scratch`, `DELETE_SITES` table | `test_deletes_only_exact_recorded_paths`, `test_scratch_deletes_only_the_exact_dir_it_made`, `test_rescan_indexes_the_import_folder_and_leaves_it_alone` |
| The Flash page never shows absent parts as the text "null" (the first real screenshot did) | every render in `flash.js` goes through `put()`, which drops null parts | `test_flash_page_never_renders_null_as_text` |
| No private IPs, `/home/<user>` paths, node keys or channel URLs in the repo | CI | `test_no_private_ip_addresses`, `test_no_home_directory_usernames`, `test_no_node_keys_or_secrets`, `test_no_meshtastic_keys_or_channel_urls` |
| Every test named in this table exists (stale names once survived a rename) | CI | `test_agents_rule_table_names_real_tests` |
| Vendored JS/CSS is unmodified and licensed | pinned SHA-256 | `test_vendored_files_unchanged_and_licensed` |
| Every file `index.html`/`app.js` references exists | CI | `test_index_references_existing_files`, `test_app_imports_exist` |
| TX power is shown as the effective output when the radio caps it: the node only reports its setting (a MeshStick 1262 showed 30 dBm while transmitting at 22) | `tx_power_display`, `radio.tx_power_cap_dbm`; status adds `self.lora.tx_power` | `tests/test_tx_power.py` |
| No test doubles in `src/`; fakes live in `tests/` (`fakes.py`, `fake_firmware.py`) | review | – |
| No employer names anywhere; the org is SMF Works | maintainers' private deny-terms scan before every push | – |

## Working on the radio

Never transmit over RF from tests or scripts without the owner's go-ahead. Reading the node DB,
config, channels and stats, and setting the clock, are local and do not use RF. `tests/test_sim.py`
runs against `meshtasticd -s` (real firmware, simulated radio, nothing reaches RF) and is skipped
unless `MTX_SIM_HOST` is set.

Never reflash, reset or reconfigure a board you were not asked to touch. Flash tests use
`tests/fake_esptool.py`, `tests/fake_flash.py` (fake sysfs/dev/proc trees and UF2 drives) and fake
HTTP; they never open a real port. If another program owns a
serial port, leave it alone.
