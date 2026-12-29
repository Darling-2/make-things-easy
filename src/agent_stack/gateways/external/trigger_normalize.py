"""Linear / GitHub webhook payload 归一化（从 `triggers.py` 分出的纯函数面）。

只做形状校验与 `_request` 组装，不读配置/不落盘；事件类型合法域与
请求原语来自 `trigger_base.py`。`triggers.py` 原样再导出本模块函数，
既有 `triggers.normalize_linear` / `normalize_github_event` 引用不变。
"""
from __future__ import annotations

from agent_stack.gateways.external.trigger_base import (
    GITHUB_EVENT_TYPES,
    LINEAR_EVENT_TYPES,
    WORKFLOW_FAILURE_CONCLUSIONS,
    NormalizedRequest,
    TriggerError,
    _as_dict,
    _by_suffix,
    _compose_goal,
    _or_dict,
    _paren_suffix,
    _request,
    _text,
)


def _linear_opt_str(data: dict, key: str, label: str) -> str:
    """Linear 可选字符串字段：缺失/None 写空串，有值必须是
    字符串——类型不对是形状坏掉，明确拒绝，不拿 repr 拼正文。"""
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TriggerError(f"linear {label} data.{key} 不是字符串")
    return value


def _linear_opt_obj(data: dict, key: str, label: str) -> dict:
    """Linear 可选嵌套对象（team/project/creator）：缺失/None
    写空 dict，有值必须是对象，形状坏掉明确拒绝。"""
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TriggerError(f"linear {label} data.{key} 不是对象")
    return value


def _linear_comment_request(cfg: TriggerConfig, payload: dict,
                            data: dict, *, obj_type: str, action: str,
                            obj_id: str, event_key: str):
    """Linear comment 事件：从评论正文与所属 issue 组装请求。"""
    body = str(data.get("body") or "").strip()
    if not obj_id or not body:
        raise TriggerError("linear Comment 缺 data.id/data.body")
    issue = data.get("issue") \
        if isinstance(data.get("issue"), dict) else {}
    identifier = str(issue.get("identifier") or "")
    issue_title = str(issue.get("title") or "")
    title = (f"Linear 评论 {identifier}：{issue_title}"
             if identifier or issue_title else "Linear 新评论")
    user = data.get("user") if isinstance(data.get("user"), dict) \
        else {}
    return _request(
        cfg,
        goal=_compose_goal(title, body, cfg.goal_template),
        event_key=event_key,
        note=f"Linear comment {identifier or obj_id} {action}",
        reply_to=str(issue.get("url") or payload.get("url") or ""),
        meta={"platform": "linear", "action": action,
              "type": obj_type, "identifier": identifier,
              "issue_id": str(data.get("issueId")
                              or issue.get("id") or ""),
              "user": str(user.get("name") or "")})


def _linear_project_request(cfg: TriggerConfig, payload: dict,
                            data: dict, *, obj_type: str, action: str,
                            obj_id: str, event_key: str):
    """Linear project 事件归一化。"""
    name = str(data.get("name") or "")
    if not obj_id or not name:
        raise TriggerError("linear Project 缺 data.id/data.name")
    state = data.get("state")
    if isinstance(state, dict):
        state_name = str(state.get("name") or "")
    elif isinstance(data.get("status"), dict):
        state_name = str(data["status"].get("name") or "")
    else:
        state_name = str(state or "")
    return _request(
        cfg,
        goal=_compose_goal(name, str(data.get("description") or ""),
                           cfg.goal_template),
        event_key=event_key,
        note=f"Linear project {name} {action}",
        reply_to=str(data.get("url") or payload.get("url") or ""),
        meta={"platform": "linear", "action": action,
              "type": obj_type, "state": state_name})


def _cycle_number_invalid(number) -> bool:
    """Cycle 编号非空时必须是正整数（bool 是 int 子类，需显式拒绝）。"""
    if number is None:
        return False
    return (isinstance(number, bool) or not isinstance(number, int)
            or number <= 0)


def _cycle_missing(obj_id: str, starts: str, ends: str,
                   name: str, number) -> bool:
    """Cycle 缺 id/起止时间，或 name 与 number 同时为空。"""
    return (not obj_id or not starts or not ends
            or (not name and number is None))


def _cycle_title(name: str, number) -> str:
    """Cycle 标题：name 与 number 都在时组合，否则只取其一。"""
    if name and number is not None:
        return f"Linear Cycle {number}：{name}"
    if name:
        return f"Linear Cycle：{name}"
    return f"Linear Cycle {number}"


def _cycle_description(data: dict, starts: str, ends: str,
                       team_label: str, completed: str) -> str:
    """Cycle 正文：描述加起止区间，可选团队与完成时间，过滤空行。"""
    lines = [_linear_opt_str(data, "description", "Cycle").strip(),
             f"周期：{starts} → {ends}"]
    if team_label:
        lines.append(f"团队：{team_label}")
    if completed:
        lines.append(f"已完成：{completed}")
    return "\n".join(line for line in lines if line)


def _linear_cycle_request(cfg: TriggerConfig, payload: dict,
                          data: dict, *, obj_type: str, action: str,
                          obj_id: str, event_key: str):
    """Linear cycle 事件归一化（校验编号/起止与团队）。"""
    name = _linear_opt_str(data, "name", "Cycle").strip()
    number = data.get("number")
    if _cycle_number_invalid(number):
        raise TriggerError("linear Cycle data.number 不是正整数")
    starts = _linear_opt_str(data, "startsAt", "Cycle").strip()
    ends = _linear_opt_str(data, "endsAt", "Cycle").strip()
    completed = _linear_opt_str(
        data, "completedAt", "Cycle").strip()
    if _cycle_missing(obj_id, starts, ends, name, number):
        raise TriggerError(
            "linear Cycle 缺 data.id/data.startsAt/data.endsAt，"
            "或 name 与 number 都没有")
    team = _linear_opt_obj(data, "team", "Cycle")
    team_label = _linear_opt_str(team, "key", "Cycle.team") \
        or _linear_opt_str(team, "name", "Cycle.team")
    title = _cycle_title(name, number)
    body = _cycle_description(data, starts, ends, team_label, completed)
    return _request(
        cfg,
        goal=_compose_goal(title, body, cfg.goal_template),
        event_key=event_key,
        note=f"Linear cycle {number if number is not None else obj_id}"
             f" {action}",
        reply_to=_linear_opt_str(data, "url", "Cycle")
        or _text(payload.get("url")),
        meta={"platform": "linear", "action": action,
              "type": obj_type, "number": number, "name": name,
              "starts_at": starts, "ends_at": ends,
              "completed_at": completed, "team": team_label})


def _linear_document_request(cfg: TriggerConfig, payload: dict,
                             data: dict, *, obj_type: str, action: str,
                             obj_id: str, event_key: str):
    """Linear document 事件归一化。"""
    title = _linear_opt_str(data, "title", "Document").strip()
    if not obj_id or not title:
        raise TriggerError("linear Document 缺 data.id/data.title")
    content = _linear_opt_str(data, "content", "Document")
    project = _linear_opt_obj(data, "project", "Document")
    project_name = _linear_opt_str(
        project, "name", "Document.project").strip()
    creator = _linear_opt_obj(data, "creator", "Document")
    body = content.strip()
    if project_name:
        body = (f"{body}\n\n所属项目：{project_name}"
                if body else f"所属项目：{project_name}")
    return _request(
        cfg,
        goal=_compose_goal(title, body, cfg.goal_template),
        event_key=event_key,
        note=f"Linear document {title} {action}",
        reply_to=_linear_opt_str(data, "url", "Document")
        or _linear_opt_str(project, "url", "Document.project")
        or str(payload.get("url") or ""),
        meta={"platform": "linear", "action": action,
              "type": obj_type,
              "project_id": _linear_opt_str(
                  data, "projectId", "Document")
              or _linear_opt_str(project, "id", "Document.project"),
              "project": project_name,
              "creator": _linear_opt_str(
                  creator, "name", "Document.creator"),
              "slug_id": _linear_opt_str(
                  data, "slugId", "Document")})


def _linear_issue_request(cfg: TriggerConfig, payload: dict,
                          data: dict, *, obj_type: str, action: str,
                          obj_id: str, event_key: str):
    """Linear issue 事件归一化。"""
    title = str(data.get("title") or "")
    if not obj_id or not title:
        raise TriggerError("linear Issue 缺 data.id/data.title")
    identifier = str(data.get("identifier") or "")
    state = data.get("state") if isinstance(data.get("state"), dict) else {}
    team = data.get("team") if isinstance(data.get("team"), dict) else {}
    return _request(
        cfg,
        goal=_compose_goal(title, str(data.get("description") or ""),
                           cfg.goal_template),
        event_key=event_key,
        note=f"Linear issue {identifier or obj_id} {action}",
        reply_to=str(data.get("url") or payload.get("url") or ""),
        meta={"platform": "linear", "action": action, "type": obj_type,
              "identifier": identifier,
              "state": str(state.get("name") or ""),
              "team": str(team.get("key") or team.get("name") or "")})


def _linear_envelope(payload: dict):
    """校验 Linear webhook 外层形状，返回 (action, obj_type, data)。"""
    if not isinstance(payload, dict):
        raise TriggerError("linear payload 不是对象")
    action = _text(payload.get("action"))
    obj_type = _text(payload.get("type"))
    data = payload.get("data")
    if action not in ("create", "update", "remove") or not obj_type \
            or not isinstance(data, dict):
        raise TriggerError(
            "linear payload 缺 action(create/update/remove)/type/data，"
            "拒绝按通用形状受理")
    return action, obj_type, data


def _linear_event_filtered(cfg, kind: str, action: str,
                           data: dict) -> bool:
    """结构合法但不建任务的事件：未开启类型/remove、Comment/Document
    非 create、Cycle 无 completedAt 的 update（进度噪音）。"""
    if kind not in LINEAR_EVENT_TYPES \
            or kind not in cfg.linear_events or action == "remove":
        return True
    if kind in ("comment", "document") and action != "create":
        return True
    if kind == "cycle" and action == "update" \
            and not data.get("completedAt"):
        return True
    return False


_LINEAR_REQUEST_HANDLERS = {
    "comment": _linear_comment_request,
    "project": _linear_project_request,
    "cycle": _linear_cycle_request,
    "document": _linear_document_request,
}


def normalize_linear(cfg: TriggerConfig, payload: dict
                     ) -> NormalizedRequest | None:
    """Linear webhook 形状：{action, type, data, webhookTimestamp}。

    受理类型由 cfg.linear_events 开关决定（默认只开 issue，
    comment/project/cycle/document 配置开启才受理）；remove、
    未开启类型与未知类型（Initiative 等）是结构合法但不建
    任务，过滤返回 None。Comment/Document 只受理 create
    （编辑不是新任务）；Issue/Project 受理 create/update；
    Cycle 受理 create 与带 completedAt 的 update（进度类
    update 高频触发，过滤防噪音）。幂等键投递 id 优先
    （gateway 注入 Linear-Delivery），否则
    data.id+action+updatedAt（同状态重放去重，对象更新后
    可再触发）。
    """
    action, obj_type, data = _linear_envelope(payload)
    kind = obj_type.lower()
    if _linear_event_filtered(cfg, kind, action, data):
        return None
    obj_id = _text(data.get("id"))
    delivery = _text(payload.get("delivery_id"))
    stamp = _text(data.get("updatedAt") or data.get("createdAt"))
    event_key = delivery or f"{obj_id}:{action}:{stamp}"
    kwargs = {"obj_type": obj_type, "action": action,
              "obj_id": obj_id, "event_key": event_key}
    handler = _LINEAR_REQUEST_HANDLERS.get(
        kind, _linear_issue_request)
    return handler(cfg, payload, data, **kwargs)


def _github_opt_str(obj: dict, key: str, label: str) -> str:
    """GitHub 可选字符串字段：缺失/None 写空串，有值必须是
    字符串，否则形状从严拒绝（不拿 repr 拼正文）。"""
    value = obj.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TriggerError(f"github {label} 必须是字符串，收到 {value!r}")
    return value


def _github_login(obj: dict, key: str, label: str) -> str:
    """GitHub user/author 对象取 login：缺失写空串，有值必须
    是对象且 login 是字符串。"""
    who = obj.get(key)
    if who is None:
        return ""
    if not isinstance(who, dict):
        raise TriggerError(f"github {label} 必须是对象，收到 {who!r}")
    return _github_opt_str(who, "login", f"{label}.login")


def _github_issue_action_and_labels(cfg: TriggerConfig, payload: dict):
    action = str(payload.get("action") or "")
    if cfg.actions and action not in cfg.actions:
        return action, None
    issue = payload["issue"]
    labels = [str(x.get("name") or "") if isinstance(x, dict) else str(x)
              for x in (issue.get("labels") or [])]
    if cfg.labels and not (set(labels) & set(cfg.labels)):
        return action, None
    return action, labels


def normalize_github_issue(cfg: TriggerConfig, payload: dict
                           ) -> NormalizedRequest | None:
    """GitHub issues webhook 形状。不受理的 action/label 返回 None
    （这是过滤不是错误）；形状坏掉抛 TriggerError。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("issue"), dict):
        raise TriggerError("github_issue payload 缺 issue 对象")
    action, labels = _github_issue_action_and_labels(cfg, payload)
    if labels is None:
        return None
    issue = payload["issue"]
    repo = str((payload.get("repository") or {}).get("full_name") or "")
    number = issue.get("number")
    if not repo or number is None:
        raise TriggerError("github_issue payload 缺 repository.full_name/issue.number")
    # 幂等键：投递 id 优先（同一次投递重试去重）；没有就用
    # repo#号+action+updated_at（同状态重放去重，issue 更新后可再触发）。
    delivery = str(payload.get("delivery_id") or "")
    event_key = delivery or (
        f"{repo}#{number}:{action}:{issue.get('updated_at') or ''}")
    user = str((issue.get("user") or {}).get("login") or "")
    return _request(
        cfg,
        goal=_compose_goal(str(issue.get("title") or ""),
                           str(issue.get("body") or ""), cfg.goal_template),
        event_key=event_key,
        note=f"GitHub issue {repo}#{number} {action}"
             f"{f' by {user}' if user else ''}",
        reply_to=str(issue.get("html_url") or ""),
        meta={"repo": repo, "number": number, "action": action,
              "labels": labels})


def _github_pull_request_request(cfg: TriggerConfig, payload: dict, repo: str, delivery: str,
    event_type: str):
    """GitHub pull_request 事件归一化（按 cfg.actions 过滤）。"""
    pr = payload.get("pull_request")
    if not isinstance(pr, dict):
        raise TriggerError("github pull_request 事件缺 pull_request 对象")
    action = str(payload.get("action") or "")
    if cfg.actions and action not in cfg.actions:
        return None
    number = pr.get("number") or payload.get("number")
    if not repo or number is None:
        raise TriggerError(
            "github pull_request 缺 repository.full_name/number")
    user = str((pr.get("user") or {}).get("login") or "")
    return _request(
        cfg,
        goal=_compose_goal(str(pr.get("title") or ""),
                           str(pr.get("body") or ""),
                           cfg.goal_template),
        event_key=delivery or (
            f"{repo}#pr{number}:{action}:{pr.get('updated_at') or ''}"),
        note=f"GitHub PR {repo}#{number} {action}"
             f"{f' by {user}' if user else ''}",
        reply_to=str(pr.get("html_url") or ""),
        meta={"platform": "github", "event_type": event_type,
              "repo": repo, "number": number, "action": action})


def _github_push_messages(payload: dict):
    commits = [c for c in (payload.get("commits") or [])
               if isinstance(c, dict)]
    messages = [str(c.get("message") or "").strip() for c in commits]
    return commits, [m for m in messages if m]


def _github_push_request(cfg: TriggerConfig, payload: dict, repo: str, delivery: str,
    event_type: str):
    """GitHub push 事件归一化（删分支过滤、消息拼接）。"""
    if not repo or not str(payload.get("ref") or ""):
        raise TriggerError("github push 缺 repository.full_name/ref")
    if payload.get("deleted"):
        return None
    head = payload.get("head_commit") \
        if isinstance(payload.get("head_commit"), dict) else {}
    commits, messages = _github_push_messages(payload)
    ref = str(payload.get("ref") or "")
    title = (str(head.get("message") or "").strip().splitlines()
             or [f"push {ref}"])[0][:120]
    after = str(payload.get("after") or "")
    if not delivery and not after:
        raise TriggerError("github push 缺 delivery id/after，无法幂等")
    pusher = str((payload.get("pusher") or {}).get("name") or "")
    return _request(
        cfg,
        goal=_compose_goal(title, "\n\n".join(messages),
                           cfg.goal_template),
        event_key=delivery or f"{repo}:{ref}:{after}",
        note=f"GitHub push {repo} {ref}"
             f"{f' by {pusher}' if pusher else ''}",
        reply_to=str(head.get("url") or payload.get("compare") or ""),
        meta={"platform": "github", "event_type": event_type,
              "repo": repo, "ref": ref, "after": after,
              "commits": len(commits)})


def _github_workflow_body(run: dict, name: str, repo: str, branch: str,
                          sha: str, conclusion: str) -> str:
    body_lines = [f"workflow {name} 在 {repo}"
                  f"{f' 的 {branch} 分支' if branch else ''}"
                  f"运行失败（结论 {conclusion}），定位并修复。"]
    if sha:
        body_lines.append(f"head_sha: {sha}")
    if run.get("event"):
        body_lines.append(f"触发事件: {run['event']}")
    return "\n".join(body_lines)


def _workflow_is_failure(action: str, conclusion: str) -> bool:
    """workflow_run 仅受理 completed 且结论属于失败集合。"""
    return (action == "completed"
            and conclusion in WORKFLOW_FAILURE_CONCLUSIONS)


def _workflow_missing(repo: str, run_id, name: str) -> bool:
    """workflow_run 必填仓库、run id 与名称。"""
    return not repo or run_id is None or not name


def _workflow_event_key(repo: str, run_id, attempt, updated_at,
                        delivery: str) -> str:
    """投递 id 优先，否则用 repo/run/attempt（无 attempt 用 updated_at）。"""
    return delivery or (
        f"{repo}:workflow_run:{run_id}:"
        f"{attempt if attempt is not None else _text(updated_at)}")


def _github_workflow_run_request(cfg: TriggerConfig, payload: dict, repo: str, delivery: str,
    event_type: str):
    """GitHub workflow_run 事件归一化（仅 completed 失败结论）。"""
    run = payload.get("workflow_run")
    if not isinstance(run, dict):
        raise TriggerError(
            "github workflow_run 事件缺 workflow_run 对象")
    action = _text(payload.get("action"))
    conclusion = _text(run.get("conclusion"))
    if not _workflow_is_failure(action, conclusion):
        return None
    run_id = run.get("id")
    workflow = _as_dict(payload.get("workflow"))
    name = _text(run.get("name") or workflow.get("name"))
    if _workflow_missing(repo, run_id, name):
        raise TriggerError(
            "github workflow_run 缺 repository.full_name/"
            "workflow_run.id/name")
    branch = _text(run.get("head_branch"))
    sha = _text(run.get("head_sha"))
    attempt = run.get("run_attempt")
    actor = _text(_or_dict(run.get("actor")).get("login"))
    body = _github_workflow_body(run, name, repo, branch, sha, conclusion)
    return _request(
        cfg,
        goal=_compose_goal(
            f"CI 失败：{name}{_paren_suffix(branch)}",
            body, cfg.goal_template),
        event_key=_workflow_event_key(
            repo, run_id, attempt, run.get("updated_at"), delivery),
        note=f"GitHub workflow_run {repo} {name} {conclusion}"
             f"{_by_suffix(actor)}",
        reply_to=_text(run.get("html_url")),
        meta={"platform": "github", "event_type": event_type,
              "repo": repo, "run_id": run_id, "workflow": name,
              "branch": branch, "head_sha": sha,
              "conclusion": conclusion,
              "run_attempt": attempt})


def _github_release_request(cfg: TriggerConfig, payload: dict, repo: str, delivery: str,
    event_type: str):
    """GitHub release 事件归一化（仅 published，校验布尔标记）。"""
    action = str(payload.get("action") or "")
    if action != "published":
        # created 是草稿落账、prereleased/released/edited/
        # deleted 都不是正式发布：过滤，不验形状。
        return None
    rel = payload.get("release")
    if not isinstance(rel, dict):
        raise TriggerError("github release 事件缺 release 对象")
    rel_id = rel.get("id")
    tag = _github_opt_str(rel, "tag_name", "release.tag_name")
    if not repo or rel_id is None or \
            isinstance(rel_id, bool) or not tag.strip():
        raise TriggerError(
            "github release 缺 repository.full_name/"
            "release.id/tag_name")
    draft = rel.get("draft")
    prerelease = rel.get("prerelease")
    for flag, label in ((draft, "draft"),
                        (prerelease, "prerelease")):
        if flag is not None and not isinstance(flag, bool):
            raise TriggerError(
                f"github release.{label} 必须是布尔，收到 {flag!r}")
    if draft:
        raise TriggerError(
            "github release action=published 却 draft=true，"
            "形状自相矛盾，明确拒绝")
    name = _github_opt_str(rel, "name", "release.name").strip()
    body = _github_opt_str(rel, "body", "release.body")
    author = _github_login(rel, "author", "release.author")
    target = _github_opt_str(rel, "target_commitish",
                             "release.target_commitish")
    published_at = _github_opt_str(rel, "published_at",
                                   "release.published_at")
    lines = [f"{repo} 发布 {tag}"
             f"{'（预发布）' if prerelease else ''}"
             f"{f'，目标 {target}' if target else ''}。"]
    if body.strip():
        lines.append(body.strip())
    return _request(
        cfg,
        goal=_compose_goal(f"发布：{name or tag}",
                           "\n\n".join(lines), cfg.goal_template),
        event_key=delivery or (
            f"{repo}:release:{rel_id}:"
            f"{published_at or action}"),
        note=f"GitHub release {repo} {tag} {action}"
             f"{f' by {author}' if author else ''}",
        reply_to=_github_opt_str(rel, "html_url",
                                 "release.html_url"),
        meta={"platform": "github", "event_type": event_type,
              "repo": repo, "release_id": rel_id, "tag": tag,
              "name": name, "action": action,
              "prerelease": bool(prerelease),
              "target_commitish": target,
              "published_at": published_at})


def _github_discussion_request(cfg: TriggerConfig, payload: dict, repo: str, delivery: str,
    event_type: str):
    """GitHub discussion 事件归一化（仅 created）。"""
    action = str(payload.get("action") or "")
    if action != "created":
        # 编辑/删除/答复标记不是新任务：过滤，不验形状。
        return None
    disc = payload.get("discussion")
    if not isinstance(disc, dict):
        raise TriggerError(
            "github discussion 事件缺 discussion 对象")
    number = disc.get("number")
    disc_id = disc.get("id")
    title = _github_opt_str(disc, "title",
                            "discussion.title").strip()
    if not repo or not title or \
            (number is None and disc_id is None) or \
            isinstance(number, bool) or \
            isinstance(disc_id, bool):
        raise TriggerError(
            "github discussion 缺 repository.full_name/"
            "discussion.number 与 id/title")
    body = _github_opt_str(disc, "body", "discussion.body")
    author = _github_login(disc, "user", "discussion.user")
    category = disc.get("category")
    cat_name = cat_slug = ""
    if category is not None:
        if not isinstance(category, dict):
            raise TriggerError(
                f"github discussion.category 必须是对象，"
                f"收到 {category!r}")
        cat_name = _github_opt_str(category, "name",
                                   "discussion.category.name")
        cat_slug = _github_opt_str(category, "slug",
                                   "discussion.category.slug")
    lines = [f"{repo} 新讨论"
             f"{f'（{cat_name}）' if cat_name else ''}：{title}"]
    if body.strip():
        lines.append(body.strip())
    return _request(
        cfg,
        goal=_compose_goal(f"讨论：{title}",
                           "\n\n".join(lines), cfg.goal_template),
        event_key=delivery or (
            f"{repo}:discussion:"
            f"{number if number is not None else disc_id}:created"),
        note=f"GitHub discussion {repo}"
             f"{f'#{number}' if number is not None else ''} "
             f"{action}{f' by {author}' if author else ''}",
        reply_to=_github_opt_str(disc, "html_url",
                                 "discussion.html_url"),
        meta={"platform": "github", "event_type": event_type,
              "repo": repo, "number": number,
              "discussion_id": disc_id, "action": action,
              "category": cat_name, "category_slug": cat_slug})


def _github_event_type(payload: dict) -> str:
    event_type = str(payload.get("github_event") or "")
    if event_type:
        return event_type
    if isinstance(payload.get("issue"), dict):
        return "issues"
    if isinstance(payload.get("pull_request"), dict):
        return "pull_request"
    if isinstance(payload.get("workflow_run"), dict):
        return "workflow_run"
    if isinstance(payload.get("release"), dict):
        return "release"
    if isinstance(payload.get("discussion"), dict):
        return "discussion"
    if "ref" in payload and "commits" in payload:
        return "push"
    if "zen" in payload and "hook_id" in payload:
        return "ping"
    raise TriggerError(
        "github payload 认不出事件形状（缺 X-GitHub-Event "
        "且无 issue/pull_request/push/workflow_run/"
        "release/discussion 字段），拒绝按通用形状受理")


def normalize_github_event(cfg: TriggerConfig, payload: dict
                           ) -> NormalizedRequest | None:
    """GitHub webhook 形状（kind=webhook + scheme=github）。

    事件类型优先认 gateway 注入的 X-GitHub-Event 头
    （payload["github_event"]），没有就按形状推断
    （issue/pull_request/push/workflow_run/release/
    discussion/ping）。受理类型由 cfg.github_events 开关决定
    （默认 issues/pull_request/push，workflow_run/release/
    discussion 配置开启才受理）：issues 复用 github_issue
    口径含 action/label 过滤、pull_request action 过
    cfg.actions、push 删分支过滤、workflow_run 只受理
    completed + 失败结论（CI 变红才是任务，成功/取消/进行中
    过滤）、release 只受理 published、discussion 只受理
    created；ping、未开启类型与其余已知事件类型过滤返回
    None；形状认不出来抛错，通用 {id,title,body} 喂给
    github 源明确拒绝。
    """
    if not isinstance(payload, dict):
        raise TriggerError("github payload 不是对象")
    event_type = _github_event_type(payload)
    if event_type == "ping":
        return None
    if event_type in GITHUB_EVENT_TYPES and \
            event_type not in cfg.github_events:
        return None
    if event_type == "issues":
        return normalize_github_issue(cfg, payload)
    repo = str((payload.get("repository") or {}).get("full_name") or "")
    delivery = str(payload.get("delivery_id") or "")
    if event_type == "pull_request":
        return _github_pull_request_request(cfg, payload, repo, delivery,
                                            event_type)
    if event_type == "push":
        return _github_push_request(cfg, payload, repo, delivery, event_type)
    if event_type == "workflow_run":
        return _github_workflow_run_request(cfg, payload, repo, delivery,
                                            event_type)
    if event_type == "release":
        return _github_release_request(cfg, payload, repo, delivery,
                                       event_type)
    if event_type == "discussion":
        return _github_discussion_request(cfg, payload, repo, delivery,
                                          event_type)
    # 已知事件类型但本触发面不处理：过滤明说，不误受理也不报错
    # （GitHub 对非 2xx 会标记投递失败并重试，过滤走 202）。
    return None
