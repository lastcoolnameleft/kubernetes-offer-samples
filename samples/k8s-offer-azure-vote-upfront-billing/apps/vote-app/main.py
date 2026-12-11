from flask import Flask, abort, request, render_template
import os
import socket

from redis.exceptions import RedisError

from vote_usage import LAST_RESULT, record_vote, redis_connection

app = Flask(__name__)
app.config.from_pyfile("config_file.cfg")

button1 = os.environ.get("VOTE1VALUE") or app.config["VOTE1VALUE"]
button2 = os.environ.get("VOTE2VALUE") or app.config["VOTE2VALUE"]
button4 = os.environ.get("GETVALUE") or "View billing status"
title = os.environ.get("TITLE") or app.config["TITLE"]
if app.config["SHOWHOST"] == "true":
    title = socket.gethostname()

r = redis_connection()
r.ping()
r.setnx(button1, 0)
r.setnx(button2, 0)


@app.route("/", methods=["GET", "POST"])
def index() -> str:
    """Record votes locally; only the separate billing worker contacts Marketplace."""
    message = ""
    if request.method == "POST":
        vote = request.form.get("vote")
        if vote == "reset":
            with r.pipeline(transaction=True) as transaction:
                transaction.set(button1, 0)
                transaction.set(button2, 0)
                transaction.execute()
        elif vote == button4:
            message = r.get(LAST_RESULT) or "No hourly billing result yet. See the private billing panel for details."
        elif vote in (button1, button2):
            record_vote(r, vote)
            message = "Vote recorded."
        else:
            abort(400, description="Select a configured voting option.")
    return render_template(
        "index.html", value1=int(r.get(button1)), value2=int(r.get(button2)),
        button1=button1, button2=button2, button4=button4, title=title,
        meteringResponse=message,
    )


@app.errorhandler(RedisError)
def storage_unavailable(error: RedisError) -> tuple[str, int]:
    """Never acknowledge a vote that could not be durably recorded."""
    app.logger.error("Vote storage unavailable: %s", error)
    return "Vote storage unavailable. The vote could not be confirmed; check before retrying.", 503


if __name__ == "__main__":
    app.run()
