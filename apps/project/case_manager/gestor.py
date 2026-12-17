"""
El gestor de procesos y clientes, como pantallas del sitio.

Por que no solo el admin
------------------------
El admin de Django resuelve la sesion, los permisos y la auditoria, y por eso
fue lo primero que se puso. Pero es una herramienta de desarrollo: habla en
sus terminos --«change list», «add another»--, no se parece al sitio, y no hay
manera de darle al despacho una pantalla pensada para su trabajo, como el
panel economico. Sigue ahi para el superusuario; el trabajo del dia a dia pasa
por aqui.

Por que va en un modulo aparte de `views.py`
--------------------------------------------
`views.py` es el portal publico: lo ve cualquiera con una cedula y una clave,
y su regla es que el dinero **no sale de ahi**. Esto es lo contrario: hace
falta sesion y grupo, y el dinero es justo lo que se viene a ver. Tenerlos en
ficheros distintos hace que la confusion tenga que ser deliberada.

La puerta
---------
Todas heredan `GestorRequiredMixin` (`access.py`), que es la misma pregunta
que contesta el admin: sesion iniciada, cuenta activa, y grupo `gestor` o
superusuario. A quien ha entrado pero no tiene el grupo se le responde 404, no
403: un 403 confirma que en esa direccion hay algo.
"""

import uuid

from django.contrib import messages
from django.db import connection, transaction
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.db.models import Count, Prefetch, Q
from django.urls import reverse_lazy
from django.utils.cache import patch_vary_headers
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views.generic import DetailView, ListView, TemplateView, View
from django.views.generic.edit import CreateView, UpdateView

from . import gea_client, paz_y_salvo
from .access import GestorRequiredMixin
from .choices import Mandate, NoteKind
from .dashboard_boxes import build_boxes
from .emails import send_case_note
from .financial_chart import build_financial_chart
from .forms import CaseFinanceFormSet, CaseForm, CaseNoteForm, ClientForm
from .models import (CaseFinanceModel, CaseModel, CaseNoteModel, ClientModel,
                     PazYSalvoDocumentModel)
from .reports import client_report, crm_report

#: Paginar, buscar y ordenar los listados lo hace ahora DataTables en el
#: navegador, con todas las filas delante. Por eso las vistas ya no paginan:
#: mezclar las dos cosas seria peor que cualquiera de las dos --la caja de
#: busqueda de la tabla buscaria dentro de las veinticinco filas servidas y
#: diria que eso es todo lo que hay--.
#:
#: Es una decision de escala, no de gusto: el despacho tiene clientes y
#: asuntos en cientos, no en cientos de miles. El dia que no quepan, lo que
#: toca es el modo de servidor de DataTables, no volver a este.


def _case_notes(case):
    """
    **Todas** las notas del asunto, de la mas reciente a la mas antigua.

    El orden es explicito --`-created` y luego `-pk` para desempatar--: no se
    fia del `Meta.ordering` del modelo, que un `annotate` o un `values`
    cualquiera dejaria sin efecto. No hay limite ni recorte: si son muchas, la
    plantilla las deja en una lista con scroll.
    """
    return case.notes.select_related('created_by').order_by('-created', '-pk')


def _client_or_none(pedido):
    """
    El cliente de un `?cliente=<uuid>` de la URL, o `None`.

    Lo que llega en la URL lo escribe quien quiera, asi que hay dos maneras de
    que no sirva: que no exista ese cliente, o que el valor ni siquiera sea un
    UUID. La segunda **no** la absorbe `filter(pk=...)`: lanza
    `ValidationError` antes de tocar la base, y eso sale como un 500 por un
    enlace mal copiado.

    Las dos se tratan igual, ignorando el filtro: ensenar la lista entera es
    raro pero inofensivo, y una pagina de error por un enlace viejo no lo es.
    """
    if not pedido:
        return None

    try:
        uuid.UUID(str(pedido))
    except (ValueError, AttributeError, TypeError):
        return None

    return ClientModel.objects.filter(pk=pedido).first()


class GestorDashboardView(GestorRequiredMixin, TemplateView):
    """
    El panel economico y el gerencial.

    Es lo que en la pantalla anterior calculaba `actualizarPanelGerencial()`
    en el navegador, recorriendo `localStorage`. Ahora lo calcula la base:
    `CaseFinanceQuerySet.totals()` en **una** consulta, y las dos listas en
    una cada una.

    Las cifras y su significado estan explicados en `models.py`. La que mas
    se malentiende: `Cuota litis` al 0 % no es una expectativa, es un valor
    fijo cerrado, y cuenta como deuda.
    """

    template_name = 'case_manager/gestor/dashboard.html'
    chart_partial_template = 'case_manager/gestor/partials/financial_chart_block.html'

    def get(self, request, *args, **kwargs):
        # Cambio de periodo sin recargar: el JS pide la misma URL con esta
        # marca y recibe solo el bloque del gráfico. Los permisos ya se
        # comprobaron en `dispatch` (GestorRequiredMixin).
        if request.headers.get('X-Requested-With') == 'fetch':
            finances = list(
                CaseFinanceModel.objects.in_dashboard().select_related('case', 'case__client')
            )
            response = render(request, self.chart_partial_template, {
                'financial_chart': build_financial_chart(request, finances),
            })
            # Misma URL, dos contenidos: que el navegador no mezcle el
            # fragmento con la página completa (botón atrás).
            patch_vary_headers(response, ('X-Requested-With',))
            return response
        response = super().get(request, *args, **kwargs)
        patch_vary_headers(response, ('X-Requested-With',))
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        context['totals'] = CaseFinanceModel.objects.totals()
        context['areas'] = CaseFinanceModel.objects.by_area()
        dashboard_finances = list(
            CaseFinanceModel.objects.in_dashboard().select_related('case', 'case__client')
        )
        context['financial_chart'] = build_financial_chart(
            self.request, dashboard_finances
        )
        upcoming = []
        for finance in dashboard_finances:
            if finance.mandate != Mandate.PAYMENT:
                continue
            for payment in finance.payment_history:
                if payment.get('kind') == 'expected':
                    upcoming.append({'case': finance.case, 'amount': payment['amount'],
                                     'date': payment.get('date', '')})
        upcoming.sort(key=lambda row: (not row['date'], row['date']))
        context['upcoming_payments'] = upcoming
        context['upcoming_total'] = sum(row['amount'] for row in upcoming)
        # Sin recortar a diez. Antes la tarjeta ensenaba los diez primeros y
        # se callaba los demas: quien debia el puesto once no aparecia en
        # ninguna parte del panel, y nada en la pantalla decia que faltaba
        # nadie. Ahora vienen todos y la tabla los pagina de diez en diez,
        # que se ve igual de corto pero se puede recorrer.
        context['debtors'] = (
            CaseFinanceModel.objects.debtors()
            .select_related('case', 'case__client')
            .order_by('-agreed_fee')
        )
        context['expectations'] = (
            CaseFinanceModel.objects.expectations()
            .select_related('case', 'case__client')
            .order_by('-contingency_value')
        )
        context['boxes'] = build_boxes()
        context['counters'] = ClientModel.objects.aggregate(
            clients=Count('pk'),
            active_clients=Count('pk', filter=Q(is_active=True)),
        )
        # Contadores de asuntos en marcha: los archivados no cuentan aqui.
        # Ojo: el **dinero** si (`CaseFinanceModel.in_dashboard()` filtra por
        # `is_active`, no por archivado): lo que un cliente debe lo sigue
        # debiendo aunque su asunto este archivado.
        context['cases'] = CaseModel.objects.not_archived().aggregate(
            total=Count('pk'),
            active=Count('pk', filter=Q(is_active=True)),
        )
        return context


# ---------------------------------------------------------------------------
# Clientes
# ---------------------------------------------------------------------------

class DeletedListMixin:
    def get_template_names(self):
        if self.request.GET.get('deleted') == 'yes':
            return ['case_manager/gestor/deleted_list.html']
        return super().get_template_names()


class ClientListView(DeletedListMixin, GestorRequiredMixin, ListView):
    """
    Los clientes del despacho, con busqueda por nombre o cedula.

    La busqueda es un `icontains` sobre dos columnas y nada mas. Filtros,
    ordenamiento por columna y busqueda global estan listados como trabajo
    aparte en la cotizacion.
    """

    model = ClientModel
    template_name = 'case_manager/gestor/client_list.html'
    context_object_name = 'clients'

    def get_queryset(self):
        # `order_by` explicito y no el del modelo: `annotate` agrupa, y una
        # consulta agrupada deja de considerarse ordenada --`queryset.ordered`
        # da falso-- aunque el `Meta` diga lo contrario. Sin esto, la base
        # devuelve las filas en el orden que le apetezca y un mismo cliente
        # puede salir en dos paginas y en ninguna. La cedula, que es unica,
        # desempata a los que se llaman igual.
        if self.request.GET.get('deleted') == 'yes':
            return ClientModel.all_objects.filter(deleted_at__isnull=False).order_by('deleted_at', 'pk')
        queryset = ClientModel.objects.annotate(
            case_count=Count('cases', filter=Q(cases__deleted_at__isnull=True))
        ).order_by('full_name', 'identification')

        buscado = self.request.GET.get('q', '').strip()
        if buscado:
            queryset = queryset.filter(
                Q(full_name__icontains=buscado)
                | Q(identification__icontains=buscado)
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['q'] = self.request.GET.get('q', '')
        return context


class ClientDetailView(GestorRequiredMixin, DetailView):
    """
    La ficha de un cliente: quien es, que le debe al despacho y por que.

    Es la «ficha financiera individual» del panel aprobado, con una diferencia
    que viene del modelo y no de un capricho: alli un cliente **era** un
    asunto --una fila de `localStorage` por cedula-- y aqui un cliente puede
    tener varios. Asi que la ficha suma sus asuntos y ademas los desglosa;
    ensenar solo el ultimo, que es lo que haria una traduccion literal de
    aquella pantalla, es el mismo fallo que ya se corrigio en el portal.

    Las cifras de cabecera salen de `totals()` sobre **sus** asuntos: la misma
    consulta y las mismas reglas que el panel general, para que la ficha y el
    panel no puedan acabar diciendo cosas distintas del mismo cliente.
    """

    model = ClientModel
    template_name = 'case_manager/gestor/client_detail.html'
    context_object_name = 'client'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        cliente = self.object

        context['totals'] = CaseFinanceModel.objects.filter(
            case__client=cliente
        ).totals()

        context['cases'] = (
            CaseModel.objects.filter(client=cliente)
            .select_related('finance')
            .prefetch_related(Prefetch(
                'notes',
                queryset=CaseNoteModel.objects.order_by('-created', '-pk'),
            ))
            .order_by('-is_active', '-updated')
        )
        context['has_notes'] = any(
            case.notes.all() for case in context['cases']
        )
        context['gestor_title'] = cliente.full_name
        context['gestor_subtitle'] = _('Client file and financial summary.')
        context['gestor_section'] = 'clients'
        return context


class ClientReportView(GestorRequiredMixin, DetailView):
    """
    La ficha de un cliente, descargada como `.docx`.

    Es una vista y no un boton de JavaScript porque el documento lo arma el
    servidor: la pantalla anterior lo construia en el navegador concatenando
    HTML con lo que tuviera `localStorage` delante, asi que el informe lo
    emitia quien lo leia y decia lo que hubiera en esa maquina.
    """

    model = ClientModel

    def render_to_response(self, context, **kwargs):
        return client_report(self.object)


class CrmReportView(GestorRequiredMixin, View):
    """El consolidado del portafolio, descargado como `.docx`."""

    def get(self, request, *args, **kwargs):
        return crm_report()


class CaseReportView(GestorRequiredMixin, DetailView):
    """Descarga el estado guardado de un único proceso del cliente."""

    model = CaseModel

    def render_to_response(self, context, **kwargs):
        return client_report(self.object.client, case=self.object)


class ClientCreateView(GestorRequiredMixin, CreateView):
    model = ClientModel
    form_class = ClientForm
    template_name = 'case_manager/gestor/client_form.html'
    success_url = reverse_lazy('case_manager:gestor_client_list')

    def form_valid(self, form):
        respuesta = super().form_valid(form)
        if self.object.email:
            messages.success(
                self.request,
                _('Client %(name)s created. They will enter the portal with '
                  'their identification number and a code sent to '
                  '%(email)s.') % {
                    'name': self.object.full_name,
                    'email': self.object.email,
                },
            )
        else:
            # Sin correo no hay a donde mandar el codigo, y el cliente se
            # encontrara el portal cerrado sin saber por que. Mejor decirlo
            # ahora, cuando quien puede arreglarlo esta delante.
            messages.warning(
                self.request,
                _('Client %(name)s created, but without an email address they '
                  'cannot use the portal: the access code has nowhere to go.')
                % {'name': self.object.full_name},
            )
        return respuesta


class ClientUpdateView(GestorRequiredMixin, UpdateView):
    model = ClientModel
    form_class = ClientForm
    template_name = 'case_manager/gestor/client_form.html'
    success_url = reverse_lazy('case_manager:gestor_client_list')

    def form_valid(self, form):
        respuesta = super().form_valid(form)
        messages.success(self.request, _('Client updated.'))
        return respuesta


# ---------------------------------------------------------------------------
# Asuntos
# ---------------------------------------------------------------------------

class CaseListView(DeletedListMixin, GestorRequiredMixin, ListView):
    """
    Los asuntos del despacho, todos o los de un cliente.

    `?cliente=<uuid>` acota la lista a uno solo. Es lo que usa el boton del
    listado de clientes, y va por clave primaria y no por la busqueda de
    texto: buscar por la cedula traeria tambien a quien la tenga dentro de un
    numero de radicado, y «los asuntos de Fulano» tiene que ser exactamente
    eso.
    """

    model = CaseModel
    template_name = 'case_manager/gestor/case_list.html'
    context_object_name = 'cases'

    def get_queryset(self):
        # `note_count` para que el listado diga cuales llevan notas: la ficha
        # del asunto las tiene abajo del todo y, sin este aviso, quien busca
        # «el caso con varias notas» no tiene por donde empezar.
        if self.request.GET.get('deleted') == 'yes':
            self.cliente = None
            return CaseModel.all_objects.filter(deleted_at__isnull=False).select_related('client').order_by('deleted_at', 'pk')
        # Los archivados tienen su propia pestana: no salen en «Asuntos».
        queryset = CaseModel.objects.not_archived().select_related(
            'client', 'finance'
        ).annotate(note_count=Count('notes', distinct=True))

        # Un identificador que no existe --o que ni siquiera es un UUID-- se
        # ignora y se ensena la lista entera, en vez de reventar con un 500
        # por un enlace viejo o mal copiado. `filter(pk=...)` **no** devuelve
        # vacio con un UUID mal formado: lanza `ValidationError`, asi que hay
        # que comprobarlo antes de preguntarle a la base.
        self.cliente = _client_or_none(self.request.GET.get('cliente'))
        if self.cliente is not None:
            queryset = queryset.filter(client=self.cliente)

        buscado = self.request.GET.get('q', '').strip()
        if buscado:
            queryset = queryset.filter(
                Q(client__full_name__icontains=buscado)
                | Q(client__identification__icontains=buscado)
                | Q(case_number__icontains=buscado)
                | Q(administrative_case_number__icontains=buscado)
                | Q(police_case_number__icontains=buscado)
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['q'] = self.request.GET.get('q', '')
        context['cliente'] = self.cliente
        return context


class CaseFormMixin:
    """
    El asunto y su dinero se guardan juntos o no se guarda ninguno.

    Son dos formularios --uno del asunto, otro del formset del dinero-- y un
    solo boton. Si se guardara el asunto y fallara el dinero, quedaria un
    expediente sin esquema de honorarios que no suma en ningun panel y que
    nadie sabria que esta a medias. La transaccion lo impide.

    (`ATOMIC_REQUESTS` ya envuelve la peticion entera, pero esto no depende de
    ese ajuste: si algun dia se quita, esto sigue siendo correcto.)
    """

    model = CaseModel
    form_class = CaseForm
    template_name = 'case_manager/gestor/case_form.html'
    success_url = reverse_lazy('case_manager:gestor_case_list')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        if self.object and self.object.pk:
            context['paz_y_salvo_document'] = (
                self.object.paz_y_salvo_documents
                .order_by('-authorized_at').first()
            )
            context['notes'] = _case_notes(self.object)
            context.setdefault('note_form', CaseNoteForm())

        if 'finance_formset' not in context:
            instancia = self.object if self.object and self.object.pk else None
            context['finance_formset'] = (
                CaseFinanceFormSet(self.request.POST, instance=instancia)
                if self.request.method == 'POST'
                else CaseFinanceFormSet(instance=instancia)
            )
        return context

    def _avisar_errores(self, *formularios):
        """
        Los errores que no son de un campo, como aviso flotante.

        Un error de campo se pinta debajo de su campo y alli se ve. Los que no
        son de ningun campo --«la próxima fecha no puede ser anterior al
        pago»-- se pintaban en una franja al principio de la pagina, y quien
        acaba de darle a guardar al final de un formulario largo se queda
        mirando el final: el formulario no se envio y nada se lo dijo.

        Pasan por `messages` y no por la plantilla para que salgan por el
        mismo sitio que todo lo demas. Son de nivel error, asi que no se van
        solos.
        """
        vistos = set()

        def ocultos(formulario):
            """
            Los errores de los campos que no se pintan.

            El historial de pagos viaja en un `<input type="hidden">` --lo
            arma el navegador-- y un error suyo no tiene debajo de que campo
            salir. Antes se pintaba en una franja suelta encima de la tarjeta
            del dinero; sin esto, se perderia del todo.
            """
            for campo in formulario.hidden_fields():
                yield from campo.errors

        def anotar(errores):
            for error in errores or []:
                if error not in vistos:
                    vistos.add(error)
                    messages.error(self.request, error)

        for formulario in formularios:
            if formulario is None:
                continue
            # Un formulario tiene `non_field_errors`; un formset tiene
            # `non_form_errors` y ademas los de cada uno de sus formularios.
            if hasattr(formulario, 'non_form_errors'):
                anotar(formulario.non_form_errors())
                for interno in formulario.forms:
                    anotar(interno.non_field_errors())
                    anotar(ocultos(interno))
            else:
                anotar(formulario.non_field_errors())
                anotar(ocultos(formulario))

    def form_invalid(self, form):
        contexto = self.get_context_data(form=form)
        self._avisar_errores(form, contexto.get('finance_formset'))
        return self.render_to_response(contexto)

    def form_valid(self, form):
        formset = CaseFinanceFormSet(
            self.request.POST, instance=form.instance
        )

        if not formset.is_valid():
            # `form_invalid` vuelve a pintar la pagina; el formset con sus
            # errores tiene que ir en el contexto o se pierden.
            self._avisar_errores(formset)
            return self.render_to_response(
                self.get_context_data(form=form, finance_formset=formset)
            )

        # La etapa **de antes**, leida de la base antes de guardar. Hay que
        # cogerla aqui: despues de `form.save()` ya no existe en ningun sitio.
        etapa_anterior = (
            CaseModel.objects.filter(pk=form.instance.pk)
            .values_list('stage', flat=True)
            .first()
            if form.instance.pk
            else None
        )

        paz_antes = bool(
            form.instance.pk
            and CaseModel.objects.filter(
                pk=form.instance.pk, paz_y_salvo_authorized=True).exists()
        )

        with transaction.atomic():
            self.object = form.save()
            formset.instance = self.object
            formset.save()
            # Marcar o desmarcar la casilla es autorizar o retirar el paz y
            # salvo, igual que el boton del listado: mismo documento, mismo
            # certificado.
            paz_y_salvo.sync_authorization(self.object, paz_antes)

        messages.success(self.request, _('Case saved.'))
        self._notify_stage_change(form, etapa_anterior)
        return super(CaseFormMixin, self).form_valid(form)

    def _notify_stage_change(self, form, etapa_anterior) -> None:
        """
        Avisa al cliente de que su asunto avanzo, si procede.

        Tres condiciones, y las tres tienen que darse:

        1. que se marcara la casilla --el despacho decide cuando avisar, no
           el sistema: hay correcciones de etapa que no son novedades--;
        2. que la etapa **haya cambiado de verdad**. Guardar sin tocarla no
           es un avance, y un correo diciendo que el asunto avanzo cuando no
           ha avanzado gasta la confianza del siguiente;
        3. que sea un alta o un cambio, no un asunto recien creado sin etapa
           previa con la que comparar.

        La nota queda escrita aunque el correo no salga: es lo que pasa, y el
        expediente tiene que contarlo.
        """
        if not form.cleaned_data.get('notify_stage_change'):
            return

        if etapa_anterior is None or etapa_anterior == self.object.stage:
            return

        nota = CaseNoteModel.objects.create(
            case=self.object,
            kind=NoteKind.STAGE,
            title=_('Your procedure has moved forward'),
            body=_(
                'Your case is now at the stage «%(stage)s». We will keep you '
                'posted on any news.'
            ) % {'stage': self.object.get_stage_display()},
            visible_to_client=True,
            created_by=self.request.user,
        )

        if send_case_note(nota, request=self.request):
            messages.info(
                self.request,
                _('The client was emailed about the new stage.'),
            )
        else:
            messages.warning(
                self.request,
                _(
                    'The note was saved, but no email was sent: check that '
                    'the client has an email address on file.'
                ),
            )


class CaseCreateView(CaseFormMixin, GestorRequiredMixin, CreateView):
    """
    Alta de un asunto, con el cliente ya puesto si se vino desde su ficha.

    `?cliente=<uuid>` lo deja elegido en el desplegable. Es comodidad, no una
    restriccion: el campo sigue siendo editable, porque el desplegable es la
    unica manera de corregirse si se pulso el boton equivocado.
    """

    def get_initial(self):
        initial = super().get_initial()

        cliente = _client_or_none(self.request.GET.get('cliente'))
        if cliente is not None:
            initial['client'] = str(cliente.pk)
        return initial


class CaseUpdateView(CaseFormMixin, GestorRequiredMixin, UpdateView):
    def get_queryset(self):
        return CaseModel.objects.select_related('client', 'finance')


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class CaseToggleSettlementView(GestorRequiredMixin, View):
    """
    Autorizar o retirar el paz y salvo de un asunto, desde el listado.

    Es un `POST` y no un enlace a proposito: cambia un dato, y un `GET` que
    cambia datos lo dispara cualquier cosa que siga enlaces --un prefetch del
    navegador, un antivirus, un rastreador--.

    Y es una vista pelada y no un `UpdateView`, que es lo que era. Un
    `UpdateView` con `fields = ()` sigue construyendo un formulario de modelo,
    y un formulario de modelo valida **el objeto entero** antes de guardar:
    bastaba que un expediente antiguo tuviera una instancia que ya no
    pertenece a su servicio para que el boton contestara un 500. El asunto
    quedaba con su paz y salvo atascado y sin forma de moverlo desde la
    pantalla; justo los expedientes viejos, que son los que mas piden el
    documento.

    Aqui se cambia una columna y se guarda esa columna. Lo demas del
    expediente no se toca, asi que no hay por que revisarlo: quien lo edite de
    verdad pasara por su formulario, que si lo valida.
    """

    http_method_names = ['post']

    def post(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                # Bloqueo portable (PostgreSQL, MySQL/MariaDB, SQLite): sin
                # `of=` y sin `select_related`, que en MySQL bloquearia
                # tambien al cliente.
                asunto = get_object_or_404(
                    CaseModel.objects.select_for_update(), pk=kwargs['pk'],
                )
                if asunto.paz_y_salvo_authorized:
                    paz_y_salvo.revoke(asunto)
                else:
                    paz_y_salvo.authorize(asunto)
        except paz_y_salvo.RevocationBlocked as error:
            # Archivado y dentro de su vigencia: no se retira desde aqui.
            messages.error(request, str(error))
            return redirect('case_manager:gestor_case_list')
        # Al salir del `atomic` (la vista no es atomica, ver el decorador) se
        # confirma y salta el `on_commit`: la certificacion o la revocacion en
        # gea ya corrio en linea.

        # Sin bloqueo: el cliente se carga aparte para el mensaje.
        asunto.client = ClientModel.objects.get(pk=asunto.client_id)
        nombre = asunto.client.full_name

        if asunto.paz_y_salvo_authorized:
            self._avisar_autorizacion(request, asunto, nombre)
        else:
            self._avisar_retiro(request, asunto, nombre)
        return redirect('case_manager:gestor_case_list')

    @staticmethod
    def _transaccion_abierta():
        """True si algo mas grande (p. ej. un test) aun no confirmo: el
        `on_commit` no ha corrido y no hay resultado que contar."""
        return connection.in_atomic_block

    def _avisar_autorizacion(self, request, asunto, nombre):
        documento = (
            asunto.paz_y_salvo_documents
            .exclude(status=PazYSalvoDocumentModel.Status.REVOKED)
            .order_by('-authorized_at').first()
        )
        if (documento is None or self._transaccion_abierta()):
            messages.success(
                request,
                _('Settlement letter enabled for %(name)s.') % {'name': nombre})
        elif documento.is_certified:
            messages.success(
                request,
                _('Settlement letter enabled and certified for %(name)s.')
                % {'name': nombre})
        else:
            messages.warning(
                request,
                _('Settlement letter enabled for %(name)s, but it is not '
                  'certified yet: %(error)s. You can retry it from the case.')
                % {'name': nombre,
                   'error': documento.last_error or _('no detail available')})

    def _avisar_retiro(self, request, asunto, nombre):
        pendiente = (
            None if self._transaccion_abierta()
            else asunto.paz_y_salvo_documents.filter(
                status=PazYSalvoDocumentModel.Status.REVOKED,
                gea_revoked=False,
            ).exclude(gea_document_id='').order_by('-revoked_at').first()
        )
        if pendiente is not None:
            messages.warning(
                request,
                _('Settlement letter disabled for %(name)s, but revoking it '
                  'in gea is pending: %(error)s')
                % {'name': nombre,
                   'error': pendiente.last_error or _('no detail available')})
        else:
            messages.success(
                request,
                _('Settlement letter disabled for %(name)s.') % {'name': nombre})


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class CaseRetryCertificationView(GestorRequiredMixin, View):
    """
    Reintenta la certificacion de un paz y salvo que no llego a gea.

    `POST` con CSRF y el mismo permiso que el resto del gestor. Certifica en
    linea --el request espera a gea, con los timeouts de `gea_client`-- y
    vuelve a la ficha con el resultado real: certificado, o el motivo del
    fallo. Ignora el tope de intentos: si alguien pulsa el boton es que quiere
    que se intente. No es atomica para no tener una transaccion abierta
    mientras se espera a gea.
    """

    http_method_names = ['post']

    def post(self, request, *args, **kwargs):
        asunto = get_object_or_404(CaseModel, pk=kwargs['pk'])
        documento = (
            asunto.paz_y_salvo_documents
            .exclude(status=PazYSalvoDocumentModel.Status.REVOKED)
            .order_by('-authorized_at').first()
        )

        if documento is None or not documento.can_retry:
            messages.info(request, _('There is nothing to retry.'))
        elif not gea_client.is_configured():
            messages.error(
                request,
                _('gea is not configured: the settlement letter cannot be '
                  'certified yet.'))
        else:
            documento = paz_y_salvo.certify_now(documento.pk, force=True)
            if documento.is_certified:
                messages.success(
                    request, _('The settlement letter was certified.'))
            elif documento.is_revoked:
                messages.info(request, _('There is nothing to retry.'))
            else:
                messages.error(
                    request,
                    _('Certification failed: %(error)s')
                    % {'error': documento.last_error
                       or _('no detail available')})
        return redirect('case_manager:gestor_case_update', pk=asunto.pk)


class CaseNoteVisibilityView(GestorRequiredMixin, View):
    """
    Muestra u oculta una nota ya creada en el portal del cliente.

    Solo cambia `visible_to_client`: **no reenvia nada**. Si la nota se mando
    por correo, `notified_at` se queda como estaba y no se vuelve a llamar a
    `send_case_note`. Cambiar quien la ve no es avisar de nuevo.

    Va por `POST` (con el CSRF de siempre) y con el mismo permiso que el resto
    del gestor. El valor viene explicito en `visible` (`1` = la ve el cliente,
    cualquier otra cosa o ausente = interna): una casilla sin marcar no manda
    nada, y asi el envio sin JavaScript tambien dice lo que quiere.

    Con `X-Requested-With: fetch` contesta JSON y la ficha no se recarga; sin
    esa cabecera redirige a la ficha, con un aviso. La nota tiene que ser del
    asunto de la URL: si no, 404.

    `CaseNoteModel` esta registrado en auditlog, asi que el cambio deja rastro
    con el usuario, sin codigo extra.
    """

    http_method_names = ['post']

    def post(self, request, pk, note_pk):
        note = get_object_or_404(CaseNoteModel, pk=note_pk, case_id=pk)
        visible = request.POST.get('visible') == '1'

        if note.visible_to_client != visible:
            note.visible_to_client = visible
            # El actor lo fija `AuditlogMiddleware` (va detras de la
            # autenticacion en `MIDDLEWARE`): no hace falta `set_actor` aqui.
            note.save(update_fields=['visible_to_client', 'updated'])

        if request.headers.get('X-Requested-With') == 'fetch':
            return JsonResponse({
                'visible': note.visible_to_client,
                'notified': note.notified_at is not None,
            })

        messages.success(
            request,
            _('The note is now visible in the portal.')
            if note.visible_to_client
            else _('The note is now internal: the client will not see it.'),
        )
        return redirect(
            reverse('case_manager:gestor_case_update', args=[pk]) + '#notas'
        )


class CaseNoteCreateView(GestorRequiredMixin, CreateView):
    """
    Anade una novedad a un asunto, y la manda al cliente si se marco.

    Es lo que el portal no tenia y por eso el cliente llamaba: la pantalla
    ensenaba la etapa y nada mas, asi que un asunto parado porque un juzgado
    no responde y otro parado porque falta su cedula se veian igual.

    Cuelga de la ficha del asunto --no tiene pagina propia-- porque una nota
    sin su expediente delante no se escribe bien.
    """

    model = CaseNoteModel
    form_class = CaseNoteForm
    http_method_names = ['post']

    def dispatch(self, request, *args, **kwargs):
        self.case = get_object_or_404(CaseModel, pk=kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return reverse('case_manager:gestor_case_update', args=[self.case.pk])

    def form_valid(self, form):
        form.instance.case = self.case
        form.instance.created_by = self.request.user
        self.object = form.save()

        messages.success(self.request, _('Note added.'))

        if form.cleaned_data.get('notify_client'):
            if send_case_note(self.object, request=self.request):
                messages.info(
                    self.request,
                    _('Emailed to %(email)s.') % {
                        'email': self.case.client.email
                    },
                )
            elif not self.object.visible_to_client:
                messages.info(
                    self.request,
                    _('Internal note: nothing was emailed to the client.'),
                )
            else:
                messages.warning(
                    self.request,
                    _(
                        'The note was saved, but no email was sent: check '
                        'that the client has an email address on file.'
                    ),
                )

        return HttpResponseRedirect(self.get_success_url())

    def form_invalid(self, form):
        """
        La nota no vale: se vuelve a la ficha con el formulario y sus errores,
        que es donde se estaba escribiendo.
        """
        from .forms import CaseFinanceFormSet as _Formset

        return render(
            self.request,
            'case_manager/gestor/case_form.html',
            {
                'form': CaseForm(instance=self.case),
                'finance_formset': _Formset(instance=self.case),
                'object': self.case,
                'notes': _case_notes(self.case),
                'note_form': form,
                'gestor_title': _('Edit case'),
                'gestor_section': 'cases',
            },
        )


class ArchivedCaseListView(GestorRequiredMixin, ListView):
    """
    Los asuntos archivados: fuera de «Asuntos», con su paz y salvo a mano.

    Archivar no da de baja: el cliente sigue viendo el asunto en el portal y
    el asunto sigue en su ficha. Aqui se consulta, se desarchiva y se baja el
    paz y salvo certificado, que se conserva al menos
    `PAZ_Y_SALVO_MIN_VALIDITY_DAYS`.
    """

    model = CaseModel
    template_name = 'case_manager/gestor/archived_list.html'
    context_object_name = 'cases'

    def get_queryset(self):
        return (
            CaseModel.objects.archived()
            .select_related('client', 'finance', 'archived_by')
            .prefetch_related(Prefetch(
                'paz_y_salvo_documents',
                queryset=PazYSalvoDocumentModel.objects
                .exclude(status=PazYSalvoDocumentModel.Status.REVOKED)
                .order_by('-authorized_at'),
                to_attr='current_documents',
            ))
            .order_by('-archived_at', 'pk')
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        for case in context['cases']:
            document = case.current_documents[0] if case.current_documents else None
            if document is not None:
                document.case = case  # evita una consulta por fila
            case.paz_y_salvo_document = document
        return context


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class CaseArchiveView(GestorRequiredMixin, View):
    """
    Archiva un asunto (`POST` con CSRF).

    No es atomica de punta a punta para que la certificacion en linea del paz
    y salvo --que `archive()` encola con `on_commit`-- corra al cerrar la
    transaccion de `archive()` y se pueda contar el resultado en el aviso.
    """

    http_method_names = ['post']

    def post(self, request, pk):
        with transaction.atomic():
            case = get_object_or_404(CaseModel.objects.select_for_update(), pk=pk)
            was_archived = case.is_archived
            case.archive(request.user)
        if was_archived:
            messages.info(request, _('The case was already archived.'))
        else:
            messages.success(request, _('Case archived.'))
            self._avisar_paz_y_salvo(request, case)
        return redirect('case_manager:gestor_case_list')

    @staticmethod
    def _avisar_paz_y_salvo(request, case):
        if not case.paz_y_salvo_authorized or connection.in_atomic_block:
            return
        document = (
            case.paz_y_salvo_documents
            .exclude(status=PazYSalvoDocumentModel.Status.REVOKED)
            .order_by('-authorized_at').first()
        )
        if document is not None and not document.is_certified:
            messages.warning(
                request,
                _('The settlement letter is not certified yet: %(error)s. It '
                  'will be retried automatically.')
                % {'error': document.last_error or _('no detail available')})


class CaseUnarchiveView(GestorRequiredMixin, View):
    """Devuelve un asunto archivado a «Asuntos» (`POST` con CSRF)."""

    http_method_names = ['post']

    @transaction.atomic
    def post(self, request, pk):
        case = get_object_or_404(CaseModel.objects.select_for_update(), pk=pk)
        case.unarchive()
        messages.success(request, _('Case moved back to the cases list.'))
        return redirect('case_manager:gestor_archived_list')


class ClientDeleteView(GestorRequiredMixin, View):
    http_method_names = ['post']

    @transaction.atomic
    def post(self, request, pk):
        client = get_object_or_404(ClientModel.objects.select_for_update(), pk=pk)
        client.soft_delete(request.user)
        messages.success(request, _('Cliente y asuntos eliminados.'))
        return redirect('case_manager:gestor_client_list')


class CaseDeleteView(GestorRequiredMixin, View):
    http_method_names = ['post']

    @transaction.atomic
    def post(self, request, pk):
        case = get_object_or_404(CaseModel.objects.select_for_update(), pk=pk)
        case.soft_delete(request.user)
        messages.success(request, _('Asunto eliminado.'))
        return redirect('case_manager:gestor_case_list')


class ClientRestoreView(GestorRequiredMixin, View):
    http_method_names = ['post']

    @transaction.atomic
    def post(self, request, pk):
        client = get_object_or_404(
            ClientModel.all_objects.select_for_update(), pk=pk, deleted_at__isnull=False,
        )
        client.restore()
        messages.success(request, _('Cliente restaurado. La vigencia no se reactiva automáticamente.'))
        return redirect('case_manager:gestor_client_update', pk=pk)
