from .views.bug_views import bug_lock_context


def bug_submission_lock(request):
    if not getattr(request, 'user', None) or not request.user.is_authenticated:
        return {}
    try:
        return bug_lock_context()
    except Exception:
        return {
            "bug_uploads_blocked": False,
            "bug_upload_block_message": "",
            "bug_payment_url": "",
            "bug_payment_since": "",
        }
