"""Shared scheduling, media resolution, affiliate composition, and publishing pipeline."""

import datetime
import glob
import json
import os
import threading

from affiliate_manager import AffiliateManager
from drive_downloader import download_video_from_drive
from publisher import Publisher
from tracker import Tracker
from video_composer import prepare_composite_reel

VIDEO_FOLDER = "GYM Girls Motivation Reels"
BOYS_VIDEO_FOLDER = "GYM Boys Motivation Reels"
GIRLS_DRIVE_FOLDER_ID = os.getenv("GIRLS_DRIVE_FOLDER_ID", "13ClBvUzc1Lc0UTrwsXCLp9Baig4eOq4e")
IST_TZ = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
_publish_lock = threading.Lock()


def ist_now():
    """Return the current timezone-aware datetime in IST."""
    return datetime.datetime.now(datetime.timezone.utc).astimezone(IST_TZ)


def active_slot(now):
    """Return the scheduled slot label ('09:00 AM' / '11:00 PM') for the given IST datetime, or None."""
    hour = now.hour
    if 8 <= hour < 12:
        return "09:00 AM"
    if 21 <= hour <= 23 or hour == 0:
        return "11:00 PM"
    return None


def _is_pending(record):
    status = str(record.get("Status", "")).strip().lower()
    return status == "scheduled"


def select_target_record(records, now, force=False, target_video_no=None, include_overdue=True):
    """Pick the next record to publish by explicit video number, force flag, current slot, or overdue slot."""
    if target_video_no is not None:
        for record in records:
            if str(record.get("Video No.")).strip() == str(target_video_no).strip():
                return record, "explicit"
        return None, None

    if force:
        for record in records:
            if _is_pending(record):
                return record, "force"
        return None, None

    today_str = now.strftime("%Y-%m-%d")
    slot = active_slot(now)
    if slot:
        for record in records:
            if (
                _is_pending(record)
                and record.get("Scheduled Date") == today_str
                and record.get("Scheduled Time") == slot
            ):
                return record, "slot"

    if include_overdue:
        for record in records:
            if _is_pending(record):
                rec_date = str(record.get("Scheduled Date", "")).strip()
                rec_time = str(record.get("Scheduled Time", "")).strip()
                try:
                    rec_dt = datetime.datetime.strptime(
                        f"{rec_date} {rec_time}", "%Y-%m-%d %I:%M %p"
                    ).replace(tzinfo=IST_TZ)
                    if rec_dt <= now:
                        return record, "overdue"
                except Exception:
                    continue

    return None, None


def resolve_video_path(file_name, video_folder=VIDEO_FOLDER, allow_drive=True, folder_id=None):
    """Locate a reel on local disk or download it from Google Drive. Returns (path, is_temp)."""
    clean_name = os.path.basename(file_name).strip()
    for candidate in (
        os.path.join(video_folder, file_name),
        os.path.join(video_folder, clean_name),
        os.path.join(video_folder, f" {clean_name}"),
    ):
        if os.path.exists(candidate):
            return candidate, False

    if not allow_drive:
        matches = glob.glob(os.path.join(video_folder, f"*{clean_name}*"))
        return (matches[0], False) if matches else (None, False)

    cloud_temp_dir = os.path.join("/tmp" if os.name != "nt" else ".", "temp_videos")
    os.makedirs(cloud_temp_dir, exist_ok=True)
    temp_path = os.path.join(cloud_temp_dir, clean_name)
    downloaded = download_video_from_drive(clean_name, temp_path, folder_id=folder_id)
    return (temp_path, True) if downloaded else (None, False)


def match_and_compose(tracker, target_record, local_path):
    """Match an affiliate product and optionally compose a product-card Reel."""
    video_no = target_record.get("Video No.")
    caption = str(target_record.get("Caption", ""))
    hashtags = str(target_record.get("Hashtags", ""))
    topic = str(target_record.get("Topic", ""))

    affiliate_mgr = AffiliateManager()
    sheet_asin = str(target_record.get("Product ASIN", "")).strip()
    matched_product = None
    if sheet_asin:
        for prod in affiliate_mgr.products:
            if prod.get("asin") == sheet_asin:
                matched_product = dict(prod)
                matched_product["affiliate_url"] = affiliate_mgr.get_affiliate_url(matched_product)
                break

    if not matched_product:
        recent_products = tracker.get_recent_promoted_products(limit=5)
        matched_product = affiliate_mgr.select_product(
            topic=topic,
            caption=caption,
            recent_product_ids=recent_products,
        )

    publish_path = local_path
    final_caption = f"{caption}\n.\n.\n{hashtags}"
    composite_video_path = None

    if matched_product:
        tracker.update_row_fields(
            video_no,
            {
                "Status": "Product Selected",
                "Product Name": matched_product.get("name", ""),
                "Product ASIN": matched_product.get("asin", ""),
                "Product Category": matched_product.get("category", ""),
                "Product Price": matched_product.get("price", ""),
                "Amazon URL": matched_product.get("amazon_url", ""),
                "Affiliate URL": matched_product.get("affiliate_url", ""),
            },
        )
        comp_path, was_combined = prepare_composite_reel(
            local_path, matched_product, output_dir=os.path.dirname(local_path)
        )
        if was_combined:
            composite_video_path = comp_path
            publish_path = comp_path
            tracker.update_status(video_no, "Video Combined")
        final_caption = affiliate_mgr.generate_affiliate_caption(caption, matched_product, hashtags)

    return matched_product, publish_path, final_caption, composite_video_path


def sync_storefront_catalog(matched_product, video_no, topic, permalink, base_dir):
    """Update affiliate_products.json and asynchronously rebuild/push static storefront HTML."""
    if not matched_product or not permalink:
        return
    try:
        catalog_path = os.path.join(base_dir, "affiliate_products.json")
        if not os.path.exists(catalog_path):
            return
        with open(catalog_path, "r", encoding="utf-8") as f:
            all_prods = json.load(f)
        updated_cat = False
        for prod in all_prods:
            if prod.get("asin") == matched_product.get("asin"):
                prod.setdefault("featured_reels", [])
                if not any(r.get("url") == permalink or r.get("reel_no") == video_no for r in prod["featured_reels"]):
                    prod["featured_reels"].insert(
                        0,
                        {"reel_no": video_no, "title": topic or f"Reel #{video_no}", "url": permalink},
                    )
                    updated_cat = True
                break
        if not updated_cat:
            return
        with open(catalog_path, "w", encoding="utf-8") as f:
            json.dump(all_prods, f, indent=2, ensure_ascii=False)

        def sync_website_async():
            try:
                import subprocess
                from jinja2 import Environment, FileSystemLoader

                env = Environment(loader=FileSystemLoader(os.path.join(base_dir, "templates")))
                rendered = env.get_template("store.html").render(products=all_prods)
                for fname in ("index.html", "store.html", "shop.html"):
                    with open(os.path.join(base_dir, fname), "w", encoding="utf-8") as sf:
                        sf.write(rendered)
                subprocess.run(
                    ["git", "add", "affiliate_products.json", "index.html", "store.html", "shop.html"],
                    cwd=base_dir,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "commit", "-m", f"Auto-sync Reel #{video_no} to storefront website"],
                    cwd=base_dir,
                    capture_output=True,
                )
                subprocess.run(["git", "push", "origin", "main"], cwd=base_dir, capture_output=True)
            except Exception as err:
                print(f"Website auto-sync notice: {err}")

        threading.Thread(target=sync_website_async, daemon=True).start()
    except Exception as sync_err:
        print(f"Storefront sync error: {sync_err}")


def run_publish_cycle(
    force=False,
    target_video_no=None,
    with_affiliate=True,
    allow_drive=True,
    sync_storefront=True,
    base_dir=None,
):
    """Execute one schedule check and publish cycle."""
    if not _publish_lock.acquire(blocking=False):
        msg = "Publish cycle already in progress; skipping duplicate trigger."
        print(msg)
        return {"success": False, "message": msg}

    try:
        return _run_publish_cycle_locked(
            force=force,
            target_video_no=target_video_no,
            with_affiliate=with_affiliate,
            allow_drive=allow_drive,
            sync_storefront=sync_storefront,
            base_dir=base_dir,
        )
    finally:
        _publish_lock.release()


def _run_publish_cycle_locked(
    force=False,
    target_video_no=None,
    with_affiliate=True,
    allow_drive=True,
    sync_storefront=True,
    base_dir=None,
):
    """Internal publish cycle implementation executed under _publish_lock."""
    now = ist_now()
    slot = active_slot(now)
    print(
        f"\n[{now.strftime('%Y-%m-%d %H:%M:%S IST')}] Triggering schedule check... "
        f"Target slot: {slot} (Force: {force}, Target Video: {target_video_no})"
    )

    tracker = Tracker()
    publisher = Publisher()
    records = tracker.get_all_records()

    target_record, _ = select_target_record(
        records, now, force=force, target_video_no=target_video_no, include_overdue=with_affiliate
    )
    if not target_record:
        msg = "No pending scheduled posts found to publish at this time."
        print(msg)
        return {"success": False, "message": msg}

    video_no = target_record.get("Video No.")
    file_name = str(target_record.get("File Name", "")).strip()
    topic = str(target_record.get("Topic", ""))

    folder_name = str(target_record.get("Folder", "")).strip()
    if not folder_name:
        try:
            folder_name = VIDEO_FOLDER if int(video_no) >= 198 else BOYS_VIDEO_FOLDER
        except Exception:
            folder_name = VIDEO_FOLDER
    drive_folder_id = GIRLS_DRIVE_FOLDER_ID if "girl" in folder_name.lower() else None

    local_path, temp_downloaded = resolve_video_path(
        file_name, video_folder=folder_name, allow_drive=allow_drive, folder_id=drive_folder_id
    )
    if not local_path:
        tracker.update_row_fields(video_no, {"Status": "Failed (Video Not Found)", "Error": "Video not found"})
        return {"success": False, "message": f"Video '{file_name}' not found locally or on Google Drive."}

    matched_product = None
    publish_path = local_path
    final_caption = f"{target_record.get('Caption', '')}\n.\n.\n{target_record.get('Hashtags', '')}"
    composite_video_path = None

    if with_affiliate:
        matched_product, publish_path, final_caption, composite_video_path = match_and_compose(
            tracker, target_record, local_path
        )

    try:
        result = publisher.publish_video(publish_path, final_caption)
        success = bool(result.get("success")) if isinstance(result, dict) else bool(result)
        if success:
            post_id = result.get("post_id", "") if isinstance(result, dict) else ""
            permalink = result.get("permalink", "") if isinstance(result, dict) else ""
            tracker.update_row_fields(
                video_no,
                {
                    "Status": "Published" if with_affiliate else "Posted",
                    "Instagram Reel ID": post_id,
                    "Instagram URL": permalink,
                    "Error": "",
                },
            )
            if sync_storefront:
                sync_storefront_catalog(
                    matched_product, video_no, topic, permalink, base_dir or os.path.dirname(__file__)
                )
            return {
                "success": True,
                "message": f"Successfully published Video No. {video_no} ({file_name}) to Instagram!",
                "permalink": permalink,
                "product": matched_product.get("name") if matched_product else "None",
            }

        err = result.get("error", "Publish failed") if isinstance(result, dict) else "Publish failed"
        tracker.update_row_fields(video_no, {"Status": "Failed", "Error": err})
        return {"success": False, "message": f"Publishing failed for Video No. {video_no}: {err}"}
    finally:
        for tmp_path in (local_path if temp_downloaded else None, composite_video_path):
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
