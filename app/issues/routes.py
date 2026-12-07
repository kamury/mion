import os
import re
import time
from datetime import datetime
from uuid import uuid4

from flask import (Blueprint, abort, current_app, flash, jsonify, redirect,
                   render_template, request, send_file, url_for)
from flask_login import current_user, login_required
from sqlalchemy import and_, or_

from ..excel import build_export, import_rows, read_rows
from ..extensions import db
from ..filters import any_condition, multi_condition
from ..files import save_upload
from ..history import add_event, record_update, snapshot
from ..notifications import notify_assignment, notify_comment
from ..models import (ISSUE_TYPES, PARENT_TYPE, PRIORITIES, Attachment,
                      Comment, Component, Customer, Issue, IssueLink, Project,
                      SavedFilter, Sprint, Status, Team, User, Idea, IdeaComment,
                      assign_components)
from ..sql_runner import run_ids_query
from ..textutils import normalize_spaces

bp = Blueprint('issues', __name__, url_prefix='/issues')


def _form_choices():
    return dict(
        users=User.query.order_by(User.name).all(),
        projects=Project.query.order_by(Project.name).all(),
        teams=Team.query.order_by(Team.name).all(),
        customers=Customer.query.order_by(Customer.name).all(),
        components=Component.query.order_by(Component.name).all(),
        sprints=Sprint.query.filter_by(is_closed=False)
                            .order_by(Sprint.start_date).all(),
        statuses=Status.query.order_by(Status.position).all(),
        # кандидаты в родители для групповой правки: эпики (для фич) и фичи
        # (для задач/багов). Конкретный тип проверяется при применении.
        parents=Issue.query.filter(Issue.type.in_(('epic', 'feature')))
                           .order_by(Issue.title).all(),
        issue_types=ISSUE_TYPES,
        priorities=PRIORITIES,
    )


def _parent_options(current_issue=None):
    """Списки возможных родителей для JS-селекта, по типам."""
    exclude_id = current_issue.id if current_issue else None
    def pack(issue_type):
        return [
            {'id': i.id, 'title': i.title}
            for i in Issue.query.filter_by(type=issue_type)
                                .order_by(Issue.title).all()
            if i.id != exclude_id
        ]
    return {'epic': pack('epic'), 'feature': pack('feature')}


def _apply_form(issue):
    """Заполняет issue из request.form. Бросает ValueError с текстом ошибки."""
    form = request.form

    issue_type = form.get('type', '')
    if issue_type not in ISSUE_TYPES:
        raise ValueError('Неизвестный тип задачи.')
    issue.type = issue_type

    title = form.get('title', '').strip()
    if not title:
        raise ValueError('Название обязательно.')
    issue.title = title
    issue.summary = normalize_spaces(form.get('summary', ''))

    priority = form.get('priority') or 'normal'
    if priority not in PRIORITIES:
        raise ValueError('Неизвестный приоритет.')
    issue.priority = priority

    parent_id = form.get('parent_id') or None
    expected_parent = PARENT_TYPE[issue_type]
    if parent_id:
        parent = db.session.get(Issue, int(parent_id))
        if not parent or expected_parent is None or parent.type != expected_parent:
            raise ValueError('Некорректный родитель для этого типа задачи.')
        if parent.id == issue.id:
            raise ValueError('Задача не может быть родителем сама себе.')
        issue.parent_id = parent.id
    else:
        issue.parent_id = None

    # reporter_id из формы не принимаем: автор задаётся при создании и не меняется
    for field in ('assignee_id', 'project_id', 'team_id',
                  'customer_id', 'sprint_id', 'status_id'):
        value = form.get(field) or None
        setattr(issue, field, int(value) if value else None)

    # Компоненты — мультивыбор
    assign_components(issue, form.getlist('component_ids'))

    if not issue.reporter_id:
        issue.reporter_id = current_user.id
    if not issue.status_id:
        first_status = Status.query.order_by(Status.position).first()
        if not first_status:
            raise ValueError('В системе нет ни одного статуса — добавь в справочниках.')
        issue.status_id = first_status.id


def _save_attachments(issue, files, comment=None):
    count = 0
    for file in files:
        if not file or not file.filename:
            continue
        rel = save_upload(file, 'attachments')
        size = os.path.getsize(os.path.join(current_app.config['UPLOAD_FOLDER'], rel))
        db.session.add(Attachment(
            issue_id=issue.id,
            comment_id=comment.id if comment else None,
            original_name=file.filename,
            stored_name=rel,
            size=size,
            uploaded_by_id=current_user.id,
        ))
        if not comment:
            add_event(issue, current_user, 'attached', new_value=file.filename)
        count += 1
    return count


def _filtered_issues(args):
    query = Issue.query
    types = [v for v in args.getlist('type') if v]
    if types:
        query = query.filter(Issue.type.in_(types))
    prios = [v for v in args.getlist('priority') if v]
    if prios:
        query = query.filter(Issue.priority.in_(prios))
    for field, column in (('status_id', Issue.status_id),
                          ('assignee_id', Issue.assignee_id),
                          ('project_id', Issue.project_id),
                          ('team_id', Issue.team_id)):
        cond = multi_condition(column, args.getlist(field))
        if cond is not None:
            query = query.filter(cond)
    # компонент — по связи M2M: находим задачу по любому из её компонентов
    comp_cond = any_condition(Issue.components, Component.id,
                              args.getlist('component_id'))
    if comp_cond is not None:
        query = query.filter(comp_cond)
    text_cond = _text_condition(Issue, Issue.comments, Comment.body, args)
    if text_cond is not None:
        query = query.filter(text_cond)
    return query.order_by(Issue.id.desc()).all()


# Где искать текст из поля «Поиск»: '' — только в названии (по умолчанию),
# 'desc' — в названии и описании, 'all' — ещё и в комментариях
TEXT_SCOPES = ('desc', 'all')


def _text_condition(model, comments_rel, comment_body, args):
    """Условие текстового поиска для задач или идей с учётом области поиска."""
    q = (args.get('q') or '').strip()
    if not q:
        return None
    like = f'%{q}%'
    scope = args.get('in') if args.get('in') in TEXT_SCOPES else ''
    conds = [model.title.ilike(like)]
    if scope in ('desc', 'all'):
        conds.append(model.summary.ilike(like))
    if scope == 'all':
        conds.append(comments_rel.any(comment_body.ilike(like)))
    return or_(*conds)


def _filtered_ideas(args):
    """Идеи для общего поиска (переключатель «включая идеи»).

    У идей нет типа и спринта, а статусы — свои, поэтому если задан фильтр по
    типу или статусу задачи, идеи под него не подходят. Остальные фильтры
    (приоритет, исполнитель, проект, команда, компонент, текст) — как у задач.
    """
    if args.get('ideas') != '1':
        return []
    if [v for v in args.getlist('type') if v] or [v for v in args.getlist('status_id') if v]:
        return []
    query = Idea.query
    prios = [v for v in args.getlist('priority') if v]
    if prios:
        query = query.filter(Idea.priority.in_(prios))
    for field, column in (('assignee_id', Idea.assignee_id),
                          ('project_id', Idea.project_id),
                          ('team_id', Idea.team_id)):
        cond = multi_condition(column, args.getlist(field))
        if cond is not None:
            query = query.filter(cond)
    comp_cond = any_condition(Idea.components, Component.id,
                              args.getlist('component_id'))
    if comp_cond is not None:
        query = query.filter(comp_cond)
    text_cond = _text_condition(Idea, Idea.comments, IdeaComment.body, args)
    if text_cond is not None:
        query = query.filter(text_cond)
    return query.order_by(Idea.id.desc()).all()


@bp.route('/')
@login_required
def index():
    issues = _filtered_issues(request.args)
    ideas = _filtered_ideas(request.args)
    saved_filters = (SavedFilter.query.filter_by(user_id=current_user.id)
                     .order_by(SavedFilter.name).all())
    return render_template('issues/index.html', issues=issues, ideas=ideas,
                           args=request.args, saved_filters=saved_filters,
                           **_form_choices())


# Поля фильтра списка задач — только их сохраняем в личный фильтр
FILTER_FIELDS = ('type', 'priority', 'status_id', 'assignee_id', 'project_id',
                 'team_id', 'component_id', 'q', 'in', 'ideas')


def _clean_filter_query(raw):
    """Оставляет в query-строке только реальные поля фильтра с непустыми значениями."""
    from werkzeug.datastructures import MultiDict
    from urllib.parse import parse_qsl, urlencode
    pairs = [(k, v) for k, v in parse_qsl(raw, keep_blank_values=False)
             if k in FILTER_FIELDS and v.strip()]
    return urlencode(pairs)


@bp.post('/filters/save')
@login_required
def filter_save():
    name = request.form.get('name', '').strip()
    query = _clean_filter_query(request.form.get('query', ''))
    if not name:
        flash('Укажите название фильтра.', 'danger')
        return redirect(url_for('issues.index') + ('?' + query if query else ''))
    existing = SavedFilter.query.filter_by(user_id=current_user.id, name=name).first()
    if existing:
        existing.params = query
    else:
        db.session.add(SavedFilter(user_id=current_user.id, name=name, params=query))
    db.session.commit()
    flash(f'Фильтр «{name}» сохранён.', 'success')
    # сразу применяем сохранённую выборку
    return redirect(url_for('issues.index') + ('?' + query if query else ''))


@bp.post('/filters/<int:filter_id>/delete')
@login_required
def filter_delete(filter_id):
    sf = db.session.get(SavedFilter, filter_id) or abort(404)
    if sf.user_id != current_user.id:
        abort(403)
    db.session.delete(sf)
    db.session.commit()
    flash('Фильтр удалён.', 'success')
    return redirect(request.referrer or url_for('issues.index'))


@bp.route('/export')
@login_required
def export():
    """Экспорт задач в xlsx (учитывает фильтры со страницы списка)."""
    issues = _filtered_issues(request.args)
    output = build_export(issues)
    return send_file(
        output,
        as_attachment=True,
        download_name='issues.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


def _import_tmp_dir():
    """Папка для файлов, ожидающих подтверждения импорта. Чистит старые."""
    tmp_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'import_tmp')
    os.makedirs(tmp_dir, exist_ok=True)
    now = time.time()
    for name in os.listdir(tmp_dir):
        path = os.path.join(tmp_dir, name)
        if now - os.path.getmtime(path) > 24 * 3600:
            os.remove(path)
    return tmp_dir


@bp.route('/import', methods=['GET', 'POST'])
@login_required
def import_excel():
    """Импорт в два шага: предпросмотр (сухой прогон) -> подтверждение."""
    result = preview = None
    token = filename = ''

    if request.method == 'POST' and request.form.get('action') == 'confirm':
        token = request.form.get('token', '')
        filename = request.form.get('filename', '')
        path = os.path.join(_import_tmp_dir(), token)
        if not re.fullmatch(r'[0-9a-f]{32}', token) or not os.path.exists(path):
            flash('Файл предпросмотра не найден (мог устареть) — загрузи его ещё раз.', 'danger')
        else:
            with open(path, 'rb') as f:
                data = f.read()
            os.remove(path)
            try:
                result = import_rows(read_rows(data, filename), current_user)
                msg = f"Импортировано задач: {result['created']}"
                if result.get('created_ideas'):
                    msg += f", идей: {result['created_ideas']}"
                flash(msg + '.', 'success')
            except Exception as e:
                db.session.rollback()
                flash(f'Ошибка импорта: {e}', 'danger')
        token = filename = ''
    elif request.method == 'POST':
        file = request.files.get('file')
        if not file or not file.filename:
            flash('Выбери файл.', 'danger')
        else:
            data = file.read()
            try:
                preview = import_rows(read_rows(data, file.filename),
                                      current_user, dry_run=True)
            except Exception as e:
                db.session.rollback()
                flash(f'Ошибка чтения файла: {e}', 'danger')
            else:
                token = uuid4().hex
                with open(os.path.join(_import_tmp_dir(), token), 'wb') as f:
                    f.write(data)
                filename = file.filename

    return render_template('issues/import.html', result=result, preview=preview,
                           token=token, filename=filename)


BULK_FIELDS = ('status_id', 'assignee_id', 'reporter_id', 'project_id',
               'team_id', 'customer_id', 'component_id', 'sprint_id')
# Поля, которые нельзя очистить (NOT NULL)
BULK_REQUIRED = {'status_id', 'reporter_id'}

# «Родителя не менять» — отличаем от «очистить» (None)
_SKIP_PARENT = object()


def _resolve_parent(issues, raw):
    """Новое значение parent_id для групповой правки по set_parent_id.

    Возвращает _SKIP_PARENT (не трогать), None (очистить) или id родителя.
    Привязать родителя можно, только когда все задачи выборки одного типа —
    иначе (и при неподходящем родителе) бросает ValueError с текстом ошибки."""
    if raw == '':
        return _SKIP_PARENT
    if raw == '__clear__':
        return None
    types = {i.type for i in issues}
    if len(types) != 1:
        raise ValueError('Родителя можно назначить, только когда все задачи '
                         'в выборке одного типа.')
    issue_type = next(iter(types))
    expected = PARENT_TYPE.get(issue_type)
    if expected is None:
        raise ValueError(f'У задач типа «{ISSUE_TYPES.get(issue_type, issue_type)}» '
                         'не может быть родителя.')
    parent = db.session.get(Issue, int(raw))
    if not parent or parent.type != expected:
        raise ValueError('Родитель не подходит по типу: фиче нужен эпик, '
                         'задаче или багу — фича.')
    if parent.id in {i.id for i in issues}:
        raise ValueError('Задача не может быть родителем сама себе.')
    return parent.id


@bp.route('/bulk', methods=['GET', 'POST'])
@login_required
def bulk():
    """Групповое редактирование: выборка по SQL + установка значений полей."""
    sql = request.form.get('query_sql', '').strip()
    action = request.form.get('action')
    issues, error = [], None

    if request.method == 'POST' and sql:
        try:
            ids = run_ids_query(sql, {'current_user_id': current_user.id})
            if ids:
                issues = (Issue.query.filter(Issue.id.in_(ids))
                          .order_by(Issue.id).all())
        except Exception as e:
            error = f'Ошибка в запросе: {e}'

        if action == 'apply' and not error:
            changes = _bulk_changes(request.form)
            parent_error = False
            if issues:
                try:
                    parent_val = _resolve_parent(issues, request.form.get('set_parent_id', ''))
                    if parent_val is not _SKIP_PARENT:
                        changes['parent_id'] = parent_val
                except ValueError as e:
                    flash(str(e), 'danger')
                    parent_error = True
            if parent_error:
                pass  # ошибка с родителем — ничего не применяем
            elif not changes:
                flash('Не выбрано ни одного поля для изменения.', 'warning')
            elif not issues:
                flash('Запрос не вернул ни одной задачи.', 'warning')
            else:
                changed = 0
                for issue in issues:
                    old = snapshot(issue)
                    _apply_bulk_changes(issue, changes)
                    if record_update(issue, old, current_user):
                        changed += 1
                db.session.commit()
                flash(f'Обновлено задач: {changed} из {len(issues)}.', 'success')

    return render_template('issues/bulk.html', sql=sql, issues=issues,
                           error=error, **_form_choices())


def _bulk_changes(form):
    """Собирает изменения полей из set_* значений формы группового блока."""
    changes = {}
    for field in BULK_FIELDS:
        raw = form.get('set_' + field, '')
        if raw == '':
            continue  # не менять
        changes[field] = None if raw == '__clear__' else int(raw)
    return changes


def _apply_bulk_changes(issue, changes):
    """Применяет собранные изменения к задаче (компонент — через M2M-синхронизацию)."""
    for field, value in changes.items():
        if field == 'component_id':
            assign_components(issue, [value] if value else [])
        else:
            setattr(issue, field, value)


@bp.post('/bulk-apply')
@login_required
def bulk_apply():
    """Групповая установка полей для всех задач текущего фильтра (со стр. «Задачи»)."""
    issues = _filtered_issues(request.form)  # фильтр приходит скрытыми полями
    changes = _bulk_changes(request.form)

    # вернёмся на тот же отфильтрованный список
    filter_args = {k: request.form.getlist(k)
                   for k in FILTER_FIELDS if request.form.getlist(k)}
    target = url_for('issues.index', **filter_args)

    if issues:
        try:
            parent_val = _resolve_parent(issues, request.form.get('set_parent_id', ''))
            if parent_val is not _SKIP_PARENT:
                changes['parent_id'] = parent_val
        except ValueError as e:
            flash(str(e), 'danger')
            return redirect(target)

    if not changes:
        flash('Не выбрано ни одного поля для изменения.', 'warning')
    elif not issues:
        flash('Под текущий фильтр не попала ни одна задача.', 'warning')
    else:
        changed = 0
        for issue in issues:
            old = snapshot(issue)
            _apply_bulk_changes(issue, changes)
            if record_update(issue, old, current_user):
                changed += 1
        db.session.commit()
        flash(f'Обновлено задач: {changed} из {len(issues)}.', 'success')
    return redirect(target)


@bp.route('/new', methods=['GET', 'POST'])
@login_required
def new():
    if request.method == 'POST':
        issue = Issue()
        try:
            _apply_form(issue)
        except ValueError as e:
            flash(str(e), 'danger')
            return render_template('issues/form.html', issue=None,
                                   form_data=request.form,
                                   parent_options=_parent_options(),
                                   **_form_choices())
        db.session.add(issue)
        db.session.flush()  # получаем issue.id
        add_event(issue, current_user, 'created')
        _save_attachments(issue, request.files.getlist('files'))
        db.session.commit()
        notify_assignment(issue, None, current_user)
        flash(f'Задача #{issue.id} создана.', 'success')
        return redirect(url_for('issues.view', issue_id=issue.id))
    # «Добавить связанную задачу» со страницы эпика/фичи: предзаполняем
    # тип, родителя и поля из родителя.
    form_data = None
    # предзаполнение типа из ссылки (например «+ Создать эпик» на роадмапе)
    arg_type = request.args.get('type')
    if arg_type in ISSUE_TYPES:
        form_data = {'type': arg_type}
    raw_parent = request.args.get('parent_id', '')
    if raw_parent.isdigit():
        parent = db.session.get(Issue, int(raw_parent))
        child_type = {'epic': 'feature', 'feature': 'task'}.get(parent.type) if parent else None
        if parent and child_type:
            form_data = {
                'type': child_type,
                'parent_id': parent.id,
                'priority': parent.priority,
                'project_id': parent.project_id or '',
                'customer_id': parent.customer_id or '',
                'team_id': parent.team_id or '',
                'component_id': parent.component_id or '',
                'sprint_id': (parent.sprint_id
                              if parent.sprint and not parent.sprint.is_closed
                              else ''),
            }
    return render_template('issues/form.html', issue=None, form_data=form_data,
                           parent_options=_parent_options(), **_form_choices())


# Как показываем связи задачи (kind -> подпись)
LINK_LABELS = {'related': 'related', 'blocks': 'blocks',
               'blocked_by': 'is blocked by'}


def _issue_links(issue):
    """Список связей задачи для отображения: {id, kind, label, other}."""
    result = []
    for link in issue.links_out:          # issue — источник
        if link.link_type == 'related':
            kind = 'related'
        else:
            kind = 'blocks'               # issue блокирует target
        result.append({'id': link.id, 'kind': kind, 'label': LINK_LABELS[kind],
                       'other': link.target})
    for link in issue.links_in:           # issue — цель
        if link.link_type == 'related':
            kind = 'related'
        else:
            kind = 'blocked_by'           # source блокирует issue
        result.append({'id': link.id, 'kind': kind, 'label': LINK_LABELS[kind],
                       'other': link.source})
    return result


@bp.route('/<int:issue_id>')
@login_required
def view(issue_id):
    issue = db.session.get(Issue, issue_id) or abort(404)
    link_options = (Issue.query.filter(Issue.id != issue.id)
                    .order_by(Issue.id.desc()).all())
    return render_template('issues/view.html', issue=issue,
                           links=_issue_links(issue), link_options=link_options,
                           **_form_choices())


@bp.route('/<int:issue_id>/panel')
@login_required
def panel(issue_id):
    """HTML-фрагмент задачи для модального окна (список задач и доски).
    Возвращает содержимое .modal-content без обёртки base.html."""
    issue = db.session.get(Issue, issue_id) or abort(404)
    link_options = (Issue.query.filter(Issue.id != issue.id)
                    .order_by(Issue.id.desc()).all())
    return render_template('issues/_panel.html', issue=issue,
                           links=_issue_links(issue), link_options=link_options,
                           **_form_choices())


def _add_blocks(source_id, target_id):
    """Добавляет ребро blocks (source блокирует target), если его ещё нет."""
    exists = IssueLink.query.filter_by(source_id=source_id, target_id=target_id,
                                       link_type='blocks').first()
    if not exists:
        db.session.add(IssueLink(source_id=source_id, target_id=target_id,
                                 link_type='blocks'))


@bp.post('/<int:issue_id>/link')
@login_required
def link_add(issue_id):
    issue = db.session.get(Issue, issue_id) or abort(404)
    anchor = url_for('issues.view', issue_id=issue.id) + '#links'
    ui_type = request.form.get('link_type')
    raw_target = request.form.get('target_id', '')
    if not raw_target.isdigit() or int(raw_target) == issue.id:
        flash('Выберите другую задачу для связи.', 'danger')
        return redirect(anchor)
    target = db.session.get(Issue, int(raw_target))
    if not target:
        flash('Задача не найдена.', 'danger')
        return redirect(anchor)

    if ui_type == 'related':
        exists = IssueLink.query.filter(
            IssueLink.link_type == 'related',
            or_(and_(IssueLink.source_id == issue.id, IssueLink.target_id == target.id),
                and_(IssueLink.source_id == target.id, IssueLink.target_id == issue.id))
        ).first()
        if not exists:
            db.session.add(IssueLink(source_id=issue.id, target_id=target.id,
                                     link_type='related'))
    elif ui_type == 'blocks':
        _add_blocks(issue.id, target.id)          # issue блокирует target
    elif ui_type == 'is_blocked_by':
        _add_blocks(target.id, issue.id)          # target блокирует issue
    else:
        flash('Неизвестный тип связи.', 'danger')
        return redirect(anchor)

    db.session.commit()
    return redirect(anchor)


@bp.post('/<int:issue_id>/link/<int:link_id>/delete')
@login_required
def link_delete(issue_id, link_id):
    link = db.session.get(IssueLink, link_id) or abort(404)
    if issue_id not in (link.source_id, link.target_id):
        abort(404)
    db.session.delete(link)
    db.session.commit()
    return redirect(url_for('issues.view', issue_id=issue_id) + '#links')


@bp.route('/<int:issue_id>/edit', methods=['GET', 'POST'])
@login_required
def edit(issue_id):
    issue = db.session.get(Issue, issue_id) or abort(404)
    if request.method == 'POST':
        old = snapshot(issue)
        try:
            _apply_form(issue)
        except ValueError as e:
            db.session.rollback()
            flash(str(e), 'danger')
            return render_template('issues/form.html', issue=issue,
                                   form_data=request.form,
                                   parent_options=_parent_options(issue),
                                   **_form_choices())
        record_update(issue, old, current_user)
        db.session.commit()
        notify_assignment(issue, old['assignee_id'], current_user)
        flash('Задача обновлена.', 'success')
        return redirect(url_for('issues.view', issue_id=issue.id))
    return render_template('issues/form.html', issue=issue, form_data=None,
                           parent_options=_parent_options(issue),
                           **_form_choices())


@bp.post('/<int:issue_id>/delete')
@login_required
def delete(issue_id):
    issue = db.session.get(Issue, issue_id) or abort(404)
    if issue.children:
        flash('Сначала удали или перенеси дочерние задачи.', 'danger')
        return redirect(url_for('issues.view', issue_id=issue.id))
    db.session.delete(issue)
    db.session.commit()
    flash(f'Задача #{issue_id} удалена.', 'success')
    return redirect(url_for('issues.index'))


@bp.post('/<int:issue_id>/comment')
@login_required
def comment(issue_id):
    issue = db.session.get(Issue, issue_id) or abort(404)
    body = normalize_spaces(request.form.get('body', '').strip())
    files = [f for f in request.files.getlist('files') if f and f.filename]
    if not body and not files:
        flash('Пустой комментарий.', 'danger')
        return redirect(url_for('issues.view', issue_id=issue.id) + '#comments')
    new_comment = Comment(issue_id=issue.id, author_id=current_user.id,
                          body=body or '')
    db.session.add(new_comment)
    db.session.flush()
    _save_attachments(issue, files, comment=new_comment)
    add_event(issue, current_user, 'commented')
    db.session.commit()
    notify_comment(issue, new_comment, current_user)
    return redirect(url_for('issues.view', issue_id=issue.id) + '#comments')


@bp.post('/<int:issue_id>/comment/<int:comment_id>/edit')
@login_required
def comment_edit(issue_id, comment_id):
    """Редактирование своего комментария (только автор)."""
    comment = db.session.get(Comment, comment_id) or abort(404)
    if comment.issue_id != issue_id:
        abort(404)
    if comment.author_id != current_user.id:
        abort(403)
    body = normalize_spaces(request.form.get('body', '').strip())
    anchor = url_for('issues.view', issue_id=issue_id) + '#comments'
    if not body:
        flash('Комментарий не может быть пустым.', 'danger')
        return redirect(anchor)
    comment.body = body
    comment.edited_at = datetime.utcnow()
    db.session.commit()
    return redirect(anchor)


@bp.post('/<int:issue_id>/attach')
@login_required
def attach(issue_id):
    issue = db.session.get(Issue, issue_id) or abort(404)
    count = _save_attachments(issue, request.files.getlist('files'))
    if count:
        db.session.commit()
        flash(f'Файлов добавлено: {count}.', 'success')
    else:
        flash('Файлы не выбраны.', 'danger')
    return redirect(url_for('issues.view', issue_id=issue.id) + '#files')


# Поля, которые можно менять прямо со страницы просмотра задачи:
# поле -> (модель для проверки id, можно ли очистить)
INLINE_FIELDS = {
    'status_id': (Status, False),
    'assignee_id': (User, True),
    'project_id': (Project, True),
    'team_id': (Team, True),
    'customer_id': (Customer, True),
    'component_id': (Component, True),
    'sprint_id': (Sprint, True),
}


@bp.post('/<int:issue_id>/set')
@login_required
def set_field(issue_id):
    """Смена одного поля со страницы просмотра задачи."""
    issue = db.session.get(Issue, issue_id) or abort(404)
    field = request.form.get('field', '')
    # В беклоге статус заперт — сначала нужен спринт
    if field == 'status_id' and issue.status_locked:
        flash('Чтобы сменить статус задачи, добавьте её в спринт.', 'danger')
        return redirect(url_for('issues.view', issue_id=issue.id))
    if field == 'priority':
        value = request.form.get('value', '')
        if value not in PRIORITIES:
            abort(400)
        old = snapshot(issue)
        issue.priority = value
        record_update(issue, old, current_user)
        db.session.commit()
        return redirect(url_for('issues.view', issue_id=issue.id))
    if field not in INLINE_FIELDS:
        abort(400)
    raw = request.form.get('value') or None
    old = snapshot(issue)
    if field == 'component_id':
        # одиночный выбор — но синхронизируем и M2M-набор компонентов
        assign_components(issue, [raw] if raw else [])
    else:
        model, nullable = INLINE_FIELDS[field]
        if raw:
            obj = db.session.get(model, int(raw)) or abort(400)
            setattr(issue, field, obj.id)
        elif nullable:
            setattr(issue, field, None)
        else:
            abort(400)
    record_update(issue, old, current_user)
    db.session.commit()
    notify_assignment(issue, old['assignee_id'], current_user)
    return redirect(url_for('issues.view', issue_id=issue.id))


@bp.post('/<int:issue_id>/set-components')
@login_required
def set_components(issue_id):
    """Установка нескольких компонентов задачи (форма: component_ids[])."""
    issue = db.session.get(Issue, issue_id) or abort(404)
    old = snapshot(issue)
    assign_components(issue, request.form.getlist('component_ids'))
    record_update(issue, old, current_user)
    db.session.commit()
    return redirect(url_for('issues.view', issue_id=issue.id))


@bp.post('/<int:issue_id>/fields')
@login_required
def set_fields(issue_id):
    """Сохранение нескольких выпадающих полей разом (из модального окна).
    Принимает JSON {field: value|null}. Пустая строка/None очищают поле."""
    issue = db.session.get(Issue, issue_id) or abort(404)
    data = request.get_json(silent=True) or {}
    old = snapshot(issue)
    for field, raw in data.items():
        if field == 'priority':
            if raw not in PRIORITIES:
                abort(400)
            issue.priority = raw
            continue
        if field == 'component_ids':
            # мультивыбор компонентов из модального окна
            assign_components(issue, raw or [])
            continue
        if field == 'component_id':
            assign_components(issue, [raw] if raw else [])
            continue
        if field not in INLINE_FIELDS:
            abort(400)
        model, nullable = INLINE_FIELDS[field]
        if raw in (None, '', '__none__'):
            if not nullable:
                abort(400)
            setattr(issue, field, None)
        else:
            obj = db.session.get(model, int(raw)) or abort(400)
            setattr(issue, field, obj.id)
    # Беклог держит только первый статус — без спринта статус не сменить
    first_status = Status.query.order_by(Status.position).first()
    if (issue.sprint_id is None and issue.type != 'epic'
            and first_status and issue.status_id != first_status.id):
        db.session.rollback()
        return jsonify(ok=False,
                       error='Чтобы сменить статус задачи, добавьте её в спринт.'), 400
    changed = record_update(issue, old, current_user)
    db.session.commit()
    notify_assignment(issue, old['assignee_id'], current_user)
    return jsonify(ok=True, changed=bool(changed))


@bp.post('/<int:issue_id>/move')
@login_required
def move(issue_id):
    """Смена статуса и/или спринта — с доски (JSON) или со страницы задачи (форма)."""
    issue = db.session.get(Issue, issue_id) or abort(404)
    data = request.get_json(silent=True) or request.form

    # Цель перемещения (статус/спринт) — с откатом к текущим значениям
    new_status_id = issue.status_id
    if 'status_id' in data and data.get('status_id'):
        status = db.session.get(Status, int(data['status_id'])) or abort(400)
        new_status_id = status.id
    new_sprint_id = issue.sprint_id
    if 'sprint_id' in data:
        raw_sprint = data.get('sprint_id') or None
        if raw_sprint:
            sprint = db.session.get(Sprint, int(raw_sprint)) or abort(400)
            new_sprint_id = sprint.id
        else:
            new_sprint_id = None

    # Беклог держит только первый статус (To Do). Менять статус задачи без
    # спринта нельзя — сначала возьмите её в спринт.
    first_status = Status.query.order_by(Status.position).first()
    if (new_sprint_id is None and issue.type != 'epic'
            and first_status and new_status_id != first_status.id):
        message = 'Чтобы сменить статус задачи, добавьте её в спринт.'
        if request.is_json:
            return jsonify(ok=False, error=message), 400
        flash(message, 'danger')
        return redirect(request.referrer or url_for('issues.view', issue_id=issue.id))

    old = snapshot(issue)
    issue.status_id = new_status_id
    issue.sprint_id = new_sprint_id
    record_update(issue, old, current_user)
    db.session.commit()

    if request.is_json:
        return jsonify(ok=True)
    return redirect(request.referrer or url_for('issues.view', issue_id=issue.id))
