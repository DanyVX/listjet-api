"""Serializable error shared by generation HTTP and event transports."""
def structured_error(message, code="UNKNOWN_ERROR", quota_status="unknown", **kwargs):
    return {"code": code, "message": str(message), "quota_status": quota_status,
            "retry_after_seconds": kwargs.get("retry_after_seconds"),
            "job_id": kwargs.get("job_id"), "job_status": kwargs.get("job_status")}
