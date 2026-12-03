"""Run one Movie Studio mastering queue pass in GitHub Actions."""
import os
os.environ["ENABLE_SCHEDULER"] = "false"
os.environ["ENABLE_INSTRUCTIONAL_VIDEO_QUEUE"] = "false"

from services.movie_render_worker import run_pending_movie_render_jobs

if __name__ == "__main__":
    run_pending_movie_render_jobs()
