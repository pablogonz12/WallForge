"""Shared interpretation of scene --check reports for batch tooling."""

def classify(report, exit_code, image_exists, skipped=()):
    if not isinstance(report, dict) or report.get('ok') is not True:
        return 'fails'
    if exit_code == 3 or report.get('supported') is False:
        return 'unsupported'
    if exit_code or not image_exists:
        return 'fails'
    status = report.get('capability', {}).get('status')
    if status in ('partial', 'unsupported'):
        return status
    if status == 'works' and report.get('fully_supported') is True:
        return 'partial' if skipped else 'works'
    return 'partial'  # old or incomplete schema never claims full fidelity
