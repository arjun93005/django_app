import json

import httpx
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from . import docker, nginx_jobs, system

ACTIONS = {**system.ACTIONS, **nginx_jobs.JOBS}


@ensure_csrf_cookie
def page(request):
    return render(request, "cockpit/cockpit.html")


@require_GET
def state(request):
    try:
        cursors = json.loads(request.GET.get("since") or "{}")
    except ValueError:
        cursors = {}
    if not isinstance(cursors, dict):
        cursors = {}
    try:
        containers = docker.containers()
    except httpx.HTTPError:
        containers = None  # the rest still works without Docker's list
    logs, cursors = docker.new_logs(containers or [], cursors)
    up = {c["service"] for c in containers or [] if c["running"]}
    return JsonResponse(
        {
            "containers": containers,
            "logs": logs,
            "since": cursors,
            "redis": system.queues(),
            "pool": system.pool() if "pgbouncer" in up or containers is None else None,
            "db": system.database(),
            "runs": system.runs(),
            "links_left": system.links_left(),
            "export": system.last_export(),
            "shop": system.comparison(),
        }
    )


@require_POST
def action(request, name):
    if name not in ACTIONS:
        raise Http404
    try:
        done = ACTIONS[name]()
    except system.Unavailable as exc:
        return JsonResponse({"error": str(exc)}, status=503)
    except httpx.HTTPError as exc:
        return JsonResponse({"error": f"No answer: {exc}"}, status=503)
    return JsonResponse(done if isinstance(done, dict) else {"message": done})


@require_POST
def switch(request, service, to):
    if service not in docker.SWITCHABLE or to not in ("on", "off"):
        raise Http404
    try:
        docker.switch(service, on=to == "on")
    except httpx.HTTPError as exc:
        return JsonResponse({"error": f"Docker could not switch {service}: {exc}"}, status=503)
    return JsonResponse({"message": f"{service} switched {to}"})


@require_POST
def price(request):
    try:
        body = json.loads(request.body)
        sku, cents = str(body["sku"]), body["cents"]
        if cents is not None and not (isinstance(cents, int) and cents > 0):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "Enter a price above zero"}, status=400)
    try:
        return JsonResponse({"message": system.set_price(sku, cents)})
    except httpx.HTTPError:
        return JsonResponse({"error": "The shop did not accept that price"}, status=502)
