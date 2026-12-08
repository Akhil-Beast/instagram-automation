import datetime
import json
import os
import sys
import threading
import time
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, send_from_directory

from publish_service import IST_TZ, run_publish_cycle

load_dotenv()

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

app = Flask(__name__)


def check_and_publish_post(force=False, target_video_no=None):
    """Publish the scheduled, overdue, forced, or targeted Reel via the shared publish pipeline."""
    return run_publish_cycle(
        force=force,
        target_video_no=target_video_no,
        with_affiliate=True,
        allow_drive=True,
        sync_storefront=True,
        base_dir=os.path.dirname(__file__),
    )


def background_scheduler_worker():
    """Background thread running an explicit IST schedule loop (09:00 AM and 11:00 PM IST)."""
    last_triggered_slot = None
    print("Background scheduler thread started. Listening for 09:00 AM and 11:00 PM IST.")
    while True:
        ist_now = datetime.datetime.now(datetime.timezone.utc).astimezone(IST_TZ)
        if ist_now.hour in (9, 23) and ist_now.minute < 15:
            slot_key = (ist_now.date(), ist_now.hour)
            if last_triggered_slot != slot_key:
                last_triggered_slot = slot_key
                try:
                    check_and_publish_post()
                except Exception as exc:
                    print(f"Scheduled publish error: {exc}")
        time.sleep(30)


if os.environ.get("DISABLE_AUTO_SCHEDULER") != "1":
    scheduler_thread = threading.Thread(target=background_scheduler_worker, daemon=True)
    scheduler_thread.start()


@app.route("/", methods=["GET"])
def index():
    if request.accept_mimetypes.accept_html and not request.accept_mimetypes.accept_json:
        return store()

    ist_now = datetime.datetime.now(datetime.timezone.utc).astimezone(IST_TZ)
    return jsonify(
        {
            "status": "online",
            "service": "Instagram Automation Bot (Amazon Affiliate Integrated)",
            "account": "@gym147boy",
            "ist_time": ist_now.strftime("%Y-%m-%d %H:%M:%S IST"),
            "endpoints": {
                "/": "Official Storefront (Browser) or Health Status (API)",
                "/store": "Official Amazon Affiliate Storefront",
                "/shop": "Official Amazon Affiliate Storefront (Alias)",
                "/ping": "Lightweight 2-byte keep-alive ping (prevents Render from sleeping)",
                "/trigger-post": "Check schedule and post current or overdue slot",
                "/trigger-post?video_no=X": "Post specific video number immediately",
                "/trigger-post?force=true": "Force post the next scheduled video immediately",
            },
        }
    )


@app.route("/store", methods=["GET"])
@app.route("/shop", methods=["GET"])
def store():
    """Serves the responsive official Amazon Affiliate storefront for @gym147boy bio."""
    try:
        catalog_path = os.path.join(os.path.dirname(__file__), "affiliate_products.json")
        if os.path.exists(catalog_path):
            with open(catalog_path, "r", encoding="utf-8") as f:
                products = json.load(f)
        else:
            products = []
        return render_template("store.html", products=products)
    except Exception as e:
        return f"Error loading storefront: {e}", 500


@app.route("/api/products", methods=["GET"])
def api_products():
    """Live JSON API returning all affiliate products, prices, and featured reels."""
    try:
        catalog_path = os.path.join(os.path.dirname(__file__), "affiliate_products.json")
        if os.path.exists(catalog_path):
            with open(catalog_path, "r", encoding="utf-8") as f:
                products = json.load(f)
        else:
            products = []
        resp = jsonify(products)
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/favicon.ico")
@app.route("/favicon.svg")
@app.route("/apple-touch-icon.png")
@app.route("/icon-192.png")
@app.route("/icon-512.png")
@app.route("/icon.png")
def serve_brand_icons():
    filename = request.path.lstrip("/")
    return send_from_directory(os.path.dirname(__file__), filename)


@app.route("/ping", methods=["GET"])
def ping():
    """Ultra-lightweight keep-alive ping for cron-job.org to keep Render active 24/7."""
    return "OK", 200, {"Content-Type": "text/plain"}


@app.route("/trigger-post", methods=["GET", "POST"])
def trigger_post():
    try:
        force = request.args.get("force", "false").lower() == "true"
        video_no = request.args.get("video_no")

        worker = threading.Thread(
            target=check_and_publish_post,
            kwargs={"force": force, "target_video_no": video_no},
            daemon=True,
        )
        worker.start()
        return "OK", 200, {"Content-Type": "text/plain"}
    except Exception as e:
        return f"Error: {e}", 500, {"Content-Type": "text/plain"}


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
