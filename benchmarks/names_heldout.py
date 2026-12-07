"""Held-out check of the write-name guess (crosstrace.mcp.ledger.guess), names only, no config and no server hints.

These 32 writes and 30 reads were written on 2026-12-07 AFTER the verb lists in ledger.py were widened, and none was looked at while widening
them. The 32 writes include names built to be hard (verbs that are also nouns, verbs the lists may not know). The earlier benchmark set in
detection.py is no longer independent: the widening was done from its misses.

    python benchmarks/names_heldout.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from crosstrace.mcp.ledger import guess  # noqa: E402

WRITES = """delete_branch create_issue update_ticket send_sms post_comment upload_document rename_folder move_file archive_channel invite_member
revoke_token grant_permission publish_release cancel_subscription schedule_meeting deploy_service drop_table truncate_logs set_config
enable_feature restore_snapshot flush_cache reboot_machine lock_account ban_user mute_channel pin_message clone_repository
provision_server resize_volume renew_certificate acknowledge_alert""".split()
READS = """get_user_profile list_open_issues search_documents read_logs describe_cluster view_invoice lookup_customer count_orders fetch_weather
check_health query_metrics inspect_container preview_changes order_history tag_list label_counts fork_count star_history follow_status
show_dashboard find_duplicates validate_schema verify_signature status_report list_branches get_branch_diff read_config
list_snapshots search_tickets get_balance""".split()

wrong_w = [n for n in WRITES if guess(n) is not True]
wrong_r = [n for n in READS if guess(n) is True]
print(f"writes: {len(WRITES) - len(wrong_w)}/{len(WRITES)} counted as writes; missed: {', '.join(wrong_w) or '-'}")
print(f"reads:  {len(READS) - len(wrong_r)}/{len(READS)} counted as reads; wrongly writes: {', '.join(wrong_r) or '-'}")
