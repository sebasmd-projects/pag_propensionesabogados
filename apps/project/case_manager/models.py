"""
Gestor de procesos y clientes: clientes, procesos y su informacion financiera.

Sustituye al almacen que hasta ahora vivia en `localStorage.propDemo`, dentro
de `apps/common/core/templates/pages/consultar_proceso.html`. Alli un
expediente era una entrada de un objeto JSON con claves de dos letras (`n`,
`s`, `hp`, `ge`, `pl`, `vl`...), el navegador de cualquier visitante recibia
**todos** los expedientes, y borrar la cache del navegador borraba el despacho.

Tres cosas que conviene entender antes de tocar nada:

1. **El saldo no es una columna.** Se calcula (`CaseFinanceModel.balance`).
   Guardarlo seria guardar dos veces el mismo hecho y abrir la puerta a que
   no coincidan; el historico de pagos, que si justificaria guardarlo, esta
   fuera del alcance contratado.

2. **Deudores y expectativas de cobro no son tablas.** Son dos preguntas
   distintas sobre `CaseFinanceModel` --quien debe, y cuanto se espera ganar
   si el pleito sale-- y viven como consultas en `CaseFinanceQuerySet`. Son
   las dos listas del panel gerencial de la pantalla aprobada.

3. **`Cuota litis` con porcentaje 0 no es cuota litis.** Es un valor fijo
   cerrado: cuenta como deuda, no como expectativa. Es la regla mas facil de
   romper sin darse cuenta de todo el modulo, y por eso esta en
   `CaseFinanceModel.is_contingency_expectation` y no repartida por las
   vistas.
"""

import os
import uuid
from datetime import timedelta

from auditlog.registry import auditlog
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models, transaction
from django.db.models import F, Q, Sum, Value
from django.db.models.functions import Coalesce, Greatest, NullIf
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from apps.common.utils.models import TimeStampedModel

from . import choices
from . import identification as ident

#: Solo digitos: la identificacion se guarda normalizada, sin puntos ni
#: espacios, porque es la clave por la que pregunta el portal publico y
#: "16.484.186" y "16484186" tienen que ser la misma persona.
only_digits = RegexValidator(
    r'^\d+$',
    _('The identification must contain digits only.'),
)


#: El campo base admite letras (pasaportes); que sean solo digitos, o cuantos,
#: lo decide `ClientModel.clean()` segun el tipo de documento.
alphanumeric = RegexValidator(
    r'^[0-9A-Za-z]+$',
    _('The identification must contain letters and digits only.'),
)


class LiveManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


class SoftDeleteModel(TimeStampedModel):
    @property
    def purge_after(self):
        if self.deleted_at is not None:
            return self.deleted_at + timedelta(days=settings.SOFT_DELETE_RETENTION_DAYS)
        return None

    deleted_at = models.DateTimeField(_('Fecha de eliminación'), null=True, blank=True, editable=False)
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='%(app_label)s_%(class)s_deleted', editable=False,
        verbose_name=_('Eliminado por'),
    )
    objects = LiveManager()
    all_objects = models.Manager()

    @transaction.atomic
    def soft_delete(self, actor, at=None):
        if self.deleted_at is not None:
            return
        self.deleted_at = at or timezone.now()
        self.deleted_by = actor
        self.is_active = False
        self.save(update_fields=['deleted_at', 'deleted_by', 'is_active', 'updated'])

    def restore(self):
        self.deleted_at = None
        self.deleted_by = None
        self.save(update_fields=['deleted_at', 'deleted_by', 'updated'])

    class Meta:
        abstract = True
        default_manager_name = 'objects'
        base_manager_name = 'all_objects'


class ClientModel(SoftDeleteModel):
    """
    Una persona con uno o mas asuntos en el despacho.

    `is_active` es la **vigencia** del servicio, que es lo que el portal
    publico ensena como `ACTIVO` / `INACTIVO`: un cliente inactivo se
    identifica bien y aun asi no ve su expediente.
    """

    id = models.UUIDField(
        'ID',
        default=uuid.uuid4,
        unique=True,
        primary_key=True,
        serialize=False,
        editable=False
    )

    identification_type = models.CharField(
        _('document type'),
        max_length=3,
        choices=choices.IdentificationType.choices,
        default=choices.IdentificationType.CC,
    )

    identification = models.CharField(
        _('identification'),
        max_length=20,
        unique=True,
        validators=[alphanumeric],
        help_text=_(
            'The number only, no dots, spaces or check digit. Passports may '
            'include letters.'
        )
    )

    verification_digit = models.CharField(
        _('check digit'),
        max_length=1,
        blank=True,
        default='',
        help_text=_('Only for NIT: the digit after the hyphen.')
    )

    full_name = models.CharField(
        _('full name'),
        max_length=255
    )

    email = models.EmailField(
        _('email'),
        max_length=255,
        blank=True,
        null=True
    )

    phone = models.CharField(
        _('phone'),
        max_length=30,
        blank=True,
        null=True
    )

    # -- Representante legal (solo NIT, todo opcional) ---------------------
    legal_rep_name = models.CharField(
        _('legal representative'),
        max_length=255,
        blank=True,
        default='',
    )

    legal_rep_identification_type = models.CharField(
        _('legal representative document type'),
        max_length=3,
        choices=choices.LegalRepIdentificationType.choices,
        blank=True,
        default='',
    )

    legal_rep_identification = models.CharField(
        _('legal representative identification'),
        max_length=20,
        blank=True,
        default='',
        validators=[alphanumeric],
    )

    legal_rep_email = models.EmailField(
        _('legal representative email'),
        max_length=255,
        blank=True,
        default='',
    )

    legal_rep_phone = models.CharField(
        _('legal representative phone'),
        max_length=30,
        blank=True,
        default='',
    )

    is_active = models.BooleanField(
        _('service in force'),
        default=True,
        help_text=_(
            'An inactive client identifies correctly but cannot see the case.'
        )
    )

    # -- El codigo de acceso al portal ------------------------------------
    #
    # Lo que habia antes era una clave **derivada**: la inicial del nombre mas
    # los cuatro ultimos digitos de la cedula. Eso no acredita a nadie. Son
    # diez mil combinaciones como mucho, se adivina con la cedula delante --que
    # es publica en media Colombia-- y no prueba que quien la teclea sea el
    # titular del proceso, que es justo lo que un expediente exige.
    #
    # Ahora el portal manda un codigo de seis cifras al correo registrado del
    # cliente. Quien lo recibe demuestra que controla ese buzon, que es el que
    # el despacho tiene anotado como suyo.
    #
    # Estos tres campos son la escalera de reenvios, y estan **en la base** y
    # no en la cache o la sesion a proposito: si vivieran en la sesion, tirar
    # la galleta la reiniciaria, y en cache con varios procesos cada uno
    # llevaria su cuenta. Lo que frena el envio de correos al buzon de un
    # tercero no puede depender de con que proceso le toque hablar.

    code_sends = models.PositiveSmallIntegerField(
        _('codes sent in the current cycle'),
        default=0,
        editable=False
    )

    last_code_sent_at = models.DateTimeField(
        _('last code sent at'),
        blank=True,
        null=True,
        editable=False
    )

    code_blocked_until = models.DateTimeField(
        _('codes blocked until'),
        blank=True,
        null=True,
        editable=False
    )

    @property
    def masked_email(self) -> str:
        """
        El correo con el centro tapado, para poder decir a donde fue el codigo.

        Sin esto la pantalla diria «te hemos mandado un codigo» y el cliente no
        sabria a cual de sus correos mirar --ni si el que el despacho tiene
        anotado sigue siendo el suyo, que es el fallo que mas llamadas genera--.

        Se tapa con un numero **fijo** de asteriscos y no con uno por letra: la
        longitud del nombre de un buzon tambien es informacion, y aqui no hace
        falta para nada.
        """
        correo = (self.email or '').strip()

        if '@' not in correo:
            return ''

        nombre, dominio = correo.rsplit('@', 1)

        if len(nombre) <= 4:
            # Un buzon corto no se puede tapar por el centro sin taparlo
            # entero: se deja la primera letra y ya.
            return f'{nombre[:1]}****@{dominio}'

        return f'{nombre[:3]}****{nombre[-3:]}@{dominio}'

    LEGAL_REP_FIELDS = (
        'legal_rep_name', 'legal_rep_identification_type',
        'legal_rep_identification', 'legal_rep_email', 'legal_rep_phone',
    )

    @property
    def is_nit(self) -> bool:
        return self.identification_type == choices.IdentificationType.NIT

    @property
    def display_identification(self) -> str:
        """`CC 1.152.225.004`, `NIT 900.123.456-7`, `PA AB123456`..."""
        return ident.format_identification(
            self.identification_type, self.identification,
            self.verification_digit,
        )

    @property
    def has_legal_rep(self) -> bool:
        return any(getattr(self, name) for name in self.LEGAL_REP_FIELDS)

    @property
    def legal_rep_display_identification(self) -> str:
        if not self.legal_rep_identification:
            return ''
        return ident.format_identification(
            self.legal_rep_identification_type,
            self.legal_rep_identification,
        )

    def clean(self):
        """
        Lo que depende del tipo de documento.

        - CC y CE: solo digitos. NIT: solo digitos, hasta 15, y el DV es
          obligatorio y tiene que cuadrar (modulo 11 de la DIAN).
        - PA: letras y digitos, en mayusculas.
        - Fuera del NIT no hay DV ni representante legal: se **rechaza**, no
          se descarta en silencio, para no borrar datos que alguien escribio.
        """
        super().clean()
        errors = {}
        id_type = self.identification_type or choices.IdentificationType.CC
        number = ident.normalize_number(self.identification, id_type)
        self.identification = number

        if number:
            if id_type != ident.PA and not number.isdigit():
                errors['identification'] = _(
                    'The identification must contain digits only.'
                )
            elif id_type == ident.NIT and len(number) > ident.NIT_MAX_DIGITS:
                errors['identification'] = _(
                    'A NIT has at most %(max)s digits.'
                ) % {'max': ident.NIT_MAX_DIGITS}

        dv = (self.verification_digit or '').strip()
        self.verification_digit = dv
        if id_type == ident.NIT:
            if 'identification' not in errors and number:
                expected = ident.nit_check_digit(number)
                if not dv:
                    errors['verification_digit'] = _(
                        'The check digit is required for a NIT.'
                    )
                elif dv != expected:
                    errors['verification_digit'] = _(
                        'The check digit does not match this NIT.'
                    )
        elif dv:
            errors['verification_digit'] = _(
                'Only a NIT has a check digit.'
            )

        rep_type = self.legal_rep_identification_type
        rep_number = ident.normalize_number(
            self.legal_rep_identification, rep_type or ident.CC
        )
        self.legal_rep_identification = rep_number
        self.legal_rep_name = ' '.join((self.legal_rep_name or '').split())

        if id_type != ident.NIT:
            if self.has_legal_rep:
                errors['legal_rep_name'] = _(
                    'Only a NIT client can have a legal representative.'
                )
        else:
            if rep_number and not rep_type:
                errors['legal_rep_identification_type'] = _(
                    'Choose the document type of the legal representative.'
                )
            elif rep_number and rep_type != ident.PA and not rep_number.isdigit():
                errors['legal_rep_identification'] = _(
                    'The identification must contain digits only.'
                )
            elif rep_type and not rep_number:
                errors['legal_rep_identification'] = _(
                    'Enter the document number of the legal representative.'
                )

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        id_type = self.identification_type or choices.IdentificationType.CC
        self.identification = ident.normalize_number(
            self.identification, id_type
        )
        if id_type != ident.NIT:
            self.verification_digit = ''
        name = ' '.join((self.full_name or '').split())
        # Una razon social ya viene escrita como se registro ("S.A.S.",
        # "& CIA"): `.title()` la estropearia.
        self.full_name = name if id_type == ident.NIT else name.title()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'{self.display_identification} - {self.full_name}'

    @transaction.atomic
    def soft_delete(self, actor, at=None):
        at = at or timezone.now()
        for case in self.cases.select_for_update():
            case.soft_delete(actor, at)
        super().soft_delete(actor, at)

    class Meta(SoftDeleteModel.Meta):
        db_table = 'apps_project_case_manager_client'
        verbose_name = _('Client')
        verbose_name_plural = _('Clients')
        ordering = ['full_name']
        indexes = [
            models.Index(fields=['identification']),
        ]


class CaseQuerySet(models.QuerySet):
    def visible_to_client(self):
        """
        Lo que el portal publico puede llegar a ensenar.

        Un caso de un cliente sin vigencia no sale por aqui: la comprobacion
        va en el queryset y no en la plantilla, porque una plantilla que no
        pinta algo sigue habiendolo recibido.
        """
        return self.filter(is_active=True, client__is_active=True,
                           deleted_at__isnull=True, client__deleted_at__isnull=True)

    def not_archived(self):
        """Los asuntos en marcha: lo que lista «Asuntos» en el gestor."""
        return self.filter(archived_at__isnull=True)

    def archived(self):
        """Los archivados: siguen vigentes para el cliente, fuera de «Asuntos»."""
        return self.filter(archived_at__isnull=False)


class LiveCaseManager(LiveManager.from_queryset(CaseQuerySet)):
    def get_queryset(self):
        return super().get_queryset().filter(client__deleted_at__isnull=True)


class CaseModel(SoftDeleteModel):
    """
    Un asunto del despacho: el expediente que ve el cliente.

    Los tres bloques de campos del final --judicial, administrativo y
    policivo-- son excluyentes y dependen de `procedure`, igual que en la
    pantalla aprobada, donde `actualizarCampos()` ensena uno y esconde los
    otros dos. Lo que alli era esconder un `<div>`, aqui lo comprueba
    `clean()`.
    """

    id = models.UUIDField(
        'ID',
        default=uuid.uuid4,
        unique=True,
        primary_key=True,
        serialize=False,
        editable=False
    )

    client = models.ForeignKey(
        ClientModel,
        on_delete=models.CASCADE,
        related_name='cases',
        verbose_name=_('client')
    )

    service = models.CharField(
        _('contracted service'),
        max_length=50,
        choices=choices.Service.choices
    )

    procedure = models.CharField(
        _('procedure type'),
        max_length=50,
        choices=choices.Procedure.choices,
        blank=True,
        null=True
    )

    area = models.CharField(
        _('area / case type'),
        max_length=50,
        choices=choices.Area.choices,
        blank=True,
        null=True
    )

    subtype = models.CharField(
        _('subtype / speciality'),
        max_length=150,
        blank=True,
        null=True
    )

    second_subtype = models.CharField(
        _('second sublevel'),
        max_length=150,
        blank=True,
        null=True
    )

    service_other = models.CharField(
        _('Otro servicio: ¿cuál?'), max_length=150, blank=True, default=''
    )

    procedure_other = models.CharField(
        _('Otro trámite: ¿cuál?'), max_length=150, blank=True, default=''
    )

    area_other = models.CharField(
        _('Otra área: ¿cuál?'), max_length=150, blank=True, default=''
    )

    subtype_other = models.CharField(
        _('Otro subtipo: ¿cuál?'), max_length=150, blank=True, default=''
    )

    second_subtype_other = models.CharField(
        _('Otro segundo subnivel: ¿cuál?'), max_length=150, blank=True, default=''
    )

    stage = models.PositiveSmallIntegerField(
        _('stage'),
        choices=choices.Stage.choices,
        default=choices.Stage.DOCUMENTS_RECEIVED
    )

    outcome = models.CharField(
        _('outcome'),
        max_length=10,
        choices=choices.Outcome.choices,
        default=choices.Outcome.PENDING,
        db_index=True,
        help_text=_(
            'Won: a contingency expectation becomes money owed. Not won: the '
            'expectation counts as 0 (the amounts are kept, so it can be '
            'reverted). Fixed fees are owed in every case.'
        )
    )

    outcome_at = models.DateTimeField(
        _('outcome set at'),
        null=True,
        blank=True,
        editable=False,
        help_text=_('When the outcome was last marked as won or not won.')
    )

    instance = models.CharField(
        _('current stage / instance'),
        max_length=100,
        blank=True,
        null=True
    )

    is_active = models.BooleanField(
        _('case in force'),
        default=True
    )

    # --- Bloque judicial: solo con `Proceso ordinario` ----------------------
    case_number = models.CharField(
        _('case number'),
        max_length=100,
        blank=True,
        null=True
    )

    court = models.CharField(
        _('court / judicial authority'),
        max_length=100,
        choices=choices.Court.choices,
        blank=True,
        null=True
    )

    city = models.CharField(
        _('city of the process'),
        max_length=100,
        blank=True,
        null=True
    )

    # --- Bloque administrativo: solo con `Administrativo` -------------------
    sector = models.CharField(
        _('nature of the procedure'),
        max_length=20,
        choices=choices.Sector.choices,
        blank=True,
        null=True
    )

    entity = models.CharField(
        _('entity / company'),
        max_length=255,
        blank=True,
        null=True
    )

    administrative_case_number = models.CharField(
        _('reference number'),
        max_length=100,
        blank=True,
        null=True
    )

    administrative_city = models.CharField(
        _('city of the procedure'),
        max_length=100,
        blank=True,
        null=True
    )

    # --- Bloque policivo: solo con `Querella policiva` ----------------------
    police_instance = models.CharField(
        _('police instance'),
        max_length=30,
        choices=choices.PoliceInstance.choices,
        blank=True,
        null=True
    )

    police_office = models.CharField(
        _('police inspection / authority'),
        max_length=255,
        blank=True,
        null=True
    )

    police_case_number = models.CharField(
        _('police case number'),
        max_length=100,
        blank=True,
        null=True
    )

    police_city = models.CharField(
        _('city / municipality'),
        max_length=100,
        blank=True,
        null=True
    )

    paz_y_salvo_authorized = models.BooleanField(
        _('paz y salvo authorized'),
        default=False,
        help_text=_(
            'The client can print the settlement letter only when the firm '
            'authorizes it here.'
        )
    )

    paz_y_salvo_authorized_at = models.DateTimeField(
        _('paz y salvo authorized at'),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            'Set when the settlement letter is authorized and cleared when '
            'it is withdrawn. It is the date printed on the document.'
        )
    )

    archived_at = models.DateTimeField(
        _('archived at'),
        null=True,
        blank=True,
        editable=False,
        db_index=True,
        help_text=_(
            'Archived cases leave the cases list but stay on the client file '
            'and in the client portal. Their money still counts.'
        )
    )

    archived_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='%(app_label)s_%(class)s_archived',
        editable=False,
        verbose_name=_('archived by'),
    )

    objects = LiveCaseManager()

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None

    @transaction.atomic
    def archive(self, actor, at=None):
        """
        Archiva el asunto: sale de «Asuntos», sigue en el cliente y el portal.

        **No toca `is_active`**: archivar no es dar de baja. El cliente sigue
        viendo el asunto y su paz y salvo, y el dinero que se debe se sigue
        contando (el panel filtra por `is_active`, no por archivado).

        Si el paz y salvo esta autorizado y todavia no certificado, se manda a
        certificar en cuanto se confirme la transaccion, sin esperar al cron.
        """
        if self.archived_at is not None:
            return
        self.archived_at = at or timezone.now()
        self.archived_by = actor
        self.save(update_fields=['archived_at', 'archived_by', 'updated'])

        from . import paz_y_salvo
        paz_y_salvo.on_case_archived(self)

    @transaction.atomic
    def unarchive(self):
        """Devuelve el asunto a «Asuntos». La vigencia del paz y salvo se conserva."""
        if self.archived_at is None:
            return
        self.archived_at = None
        self.archived_by = None
        self.save(update_fields=['archived_at', 'archived_by', 'updated'])

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        # El resultado tal y como estaba en la base, para saber en `save()` si
        # cambio y poner `outcome_at` sin que cada pantalla tenga que
        # acordarse (formulario, admin, shell).
        instance._loaded_outcome = instance.__dict__.get('outcome')
        return instance

    def save(self, *args, **kwargs):
        loaded = getattr(self, '_loaded_outcome', choices.Outcome.PENDING)
        if loaded is None:
            loaded = self.outcome
        update_fields = kwargs.get('update_fields')
        if self.outcome != loaded and (
                update_fields is None or 'outcome' in update_fields):
            self.outcome_at = (
                None if self.outcome == choices.Outcome.PENDING
                else timezone.now()
            )
            if update_fields is not None:
                kwargs['update_fields'] = set(update_fields) | {'outcome_at'}
        super().save(*args, **kwargs)
        self._loaded_outcome = self.outcome

    @property
    def detail_rows(self) -> list[tuple[str, str]]:
        """
        Las filas del bloque de detalle: lo que hay, no lo que tocaria.

        Es `pintarDetalles()` del JavaScript, que armaba este mismo bloque
        concatenando HTML con `innerHTML`. Al devolver pares y dejar que la
        plantilla los pinte, el escapado de Django se aplica solo: un nombre
        de entidad con `<` deja de poder cerrar una etiqueta.

        **No se mira el tipo de tramite**, y ese es el cambio. Antes se
        elegia el bloque con el, y los expedientes reales vienen sin el --la
        pantalla dejo de pedirlo cuando el subtipo paso a colgar del
        servicio--, asi que el despacho y la ciudad desaparecian de la ficha
        del cliente **aunque estuvieran guardados**: un asunto con
        «Juzgado del Circuito» y «Armenia» dentro se le ensenaba sin ninguno
        de los dos.

        Los tres bloques no se pisan porque un asunto no llena mas de uno: se
        recorren todos y sale lo que tenga contenido.

        La instancia y el radicado **no estan aqui**: el diseno aprobado los
        subio a la rejilla de arriba, junto al nombre y al servicio, porque
        son lo que el cliente busca primero. Salen de `public_instance` y
        `public_reference`, que es lo mismo sin importar de que bloque venga
        cada asunto.
        """
        rows = (
            # Judicial.
            (_('COURT'), self.court),
            (_('CITY OF THE PROCESS'), self.city),
            # Administrativo.
            (_('NATURE'), self.sector),
            (_('ENTITY / COMPANY'), self.entity),
            (_('CITY OF THE PROCEDURE'), self.administrative_city),
            # Policivo.
            (_('INSPECTION / AUTHORITY'), self.police_office),
            (_('CITY / MUNICIPALITY'), self.police_city),
        )

        return [(label, value) for label, value in rows if value]

    @property
    def progress(self) -> list[dict]:
        """
        La barra de progreso: cada etapa con su estado respecto de la actual.

        El JavaScript la armaba recorriendo el array `E` y comparando indices.
        La comparacion es la misma; lo que cambia es que ahora la hace el
        servidor y la plantilla solo pinta.
        """
        closed = self.is_finished_with_paz_y_salvo
        return [
            {
                'number': value + 1,
                'label': label,
                'state': (
                    'done' if value < self.stage
                    or (closed and value == self.stage)
                    else 'current' if value == self.stage
                    else ''
                ),
                'done': value < self.stage or (closed and value == self.stage),
            }
            for value, label in choices.Stage.choices
        ]

    @property
    def progress_position(self) -> int:
        """«Etapa N»: la etapa actual contada desde 1."""
        return self.stage + 1

    @property
    def progress_total(self) -> int:
        """Cuantas etapas tiene el recorrido («de N»)."""
        return len(choices.Stage.choices)

    @property
    def progress_percent(self) -> int:
        """La barra compacta de las tarjetas, de 0 a 100."""
        return round(self.progress_position * 100 / self.progress_total)

    @property
    def is_finished_with_paz_y_salvo(self) -> bool:
        """
        Finalizado y con paz y salvo autorizado: el caso esta cerrado de verdad.

        Es lo que el portal pinta en verde: la ultima etapa deja de ser «la
        actual» (azul) y pasa a ser una etapa cumplida. Sin paz y salvo el
        asunto sigue pendiente de cerrar y se queda como esta.
        """
        return (
            self.stage == choices.Stage.FINISHED
            and self.paz_y_salvo_authorized
        )

    @property
    def public_outcome(self) -> str:
        """
        El resultado que se le ensena al cliente: solo si el asunto termino.

        Un asunto en marcha con el resultado ya anotado (porque el despacho
        lo adelanto) **no** lo ensena: el resultado se comunica al cerrar, no
        antes. `Pendiente` tampoco: no hay nada que decir.
        """
        if (self.stage == choices.Stage.FINISHED
                and self.outcome != choices.Outcome.PENDING):
            return self.outcome
        return ''

    @property
    def paz_y_salvo_subject(self) -> str:
        """
        Como se nombra el asunto dentro del paz y salvo.

        Es `tipoProcesoPazYSalvoV77()` del JavaScript, con su regla intacta y
        su motivo escrito al lado en el original: **el paz y salvo no lleva
        numero de radicado**, solo identifica el tipo de tramite. Se toma lo
        mas concreto que haya, de dentro hacia fuera.
        """
        return (
            self.second_subtype_display
            or self.subtype_display
            or self.service_display
            or _('legal service entrusted')
        )

    @property
    def service_display(self):
        if choices.is_other(self.service) and self.service_other:
            return self.service_other
        return self.service

    @property
    def procedure_display(self):
        if choices.is_other(self.procedure) and self.procedure_other:
            return self.procedure_other
        return self.procedure

    @property
    def area_display(self):
        if choices.is_other(self.area) and self.area_other:
            return self.area_other
        return self.area

    @property
    def subtype_display(self):
        if choices.is_other(self.subtype) and self.subtype_other:
            return self.subtype_other
        return self.subtype

    @property
    def second_subtype_display(self):
        if choices.is_other(self.second_subtype) and self.second_subtype_other:
            return self.second_subtype_other
        return self.second_subtype

    @property
    def public_reference(self) -> str:
        """
        El radicado que ensena el portal, venga del bloque que venga.

        En la pantalla aprobada esto era `d.r || d.ra || d.rp || "—"`.
        """
        return (
            self.case_number
            or self.administrative_case_number
            or self.police_case_number
            or '—'
        )

    @property
    def public_instance(self) -> str:
        """
        La etapa o instancia que ensena el portal, venga del bloque que venga.

        En la pantalla aprobada esto era `d.i || d.ip || "—"`: el asunto
        judicial guarda su instancia en `instance` y la querella policiva en
        `police_instance`, y el cliente no tiene por que saber cual de los dos
        bloques le toco.
        """
        return self.instance or self.police_instance or '—'

    @property
    def public_mandate(self) -> str:
        """
        El esquema de honorarios, tal y como se le ensena al cliente.

        Sale del bloque economico, que por lo demas no se asoma al portal:
        esta fila es la excepcion, y esta en la pantalla aprobada
        (`modCliente`). Con cuota litis se anade el porcentaje, porque «cuota
        litis» a secas no le dice a nadie cuanto va a pagar.

        Un asunto sin bloque economico devuelve la raya, no revienta: el
        bloque se rellena despues de dar de alta el asunto, y entre una cosa y
        otra el cliente ya puede estar consultando.
        """
        finance = getattr(self, 'finance', None)

        if finance is None or not finance.mandate:
            return '—'

        if (finance.mandate == choices.Mandate.CONTINGENCY
                and finance.contingency_percentage):
            return f'{finance.get_mandate_display()} ' \
                   f'({finance.contingency_percentage} %)'

        return finance.get_mandate_display()

    @property
    def public_elapsed(self) -> str:
        """
        Cuanto lleva abierto el asunto, para el portal.

        Es la pregunta que el cliente hace por telefono --«¿cuanto llevamos
        con esto?»--, y hasta ahora solo se contestaba dentro del gestor: el
        dato estaba en el bloque economico, que al portal no se asoma. Aqui
        sale por su cuenta, sin arrastrar ninguna cifra con el.

        Un asunto sin bloque economico todavia no tiene fecha de inicio y
        devuelve la raya, igual que `public_mandate`.
        """
        finance = getattr(self, 'finance', None)
        return finance.elapsed if finance is not None else '—'

    @property
    def public_start(self):
        """El mes de inicio, o `None` si el asunto aun no tiene bloque."""
        finance = getattr(self, 'finance', None)
        return finance.start_date if finance is not None else None

    def clean(self):
        """
        Las reglas que en el navegador eran ensenar u ocultar un `<div>`.

        Esconder un campo no es validarlo: el `<select>` se edita y se manda
        lo que sea. Aqui se rechaza.
        """
        from django.core.exceptions import ValidationError

        errors = {}

        # El subtipo se valida contra la rama del servicio, no contra el area:
        # el area dejo de estar en la cadena. `subtypes_for` incluye ademas
        # los subtipos antiguos del area guardada, para que un expediente ya
        # clasificado se pueda volver a guardar tal cual.
        valid_subtypes = choices.subtypes_for(self.service, self.area)
        if self.subtype and valid_subtypes and self.subtype not in valid_subtypes:
            errors['subtype'] = _(
                'This subtype does not belong to the selected service.'
            )

        # El tercer nivel solo existe en las ramas que lo tienen. Donde no lo
        # hay, `second_subtypes_for` devuelve vacio y no se valida nada: lo
        # que traiga un expediente antiguo se respeta.
        valid_seconds = choices.second_subtypes_for(self.service, self.subtype)
        if (self.second_subtype and valid_seconds
                and self.second_subtype not in valid_seconds):
            errors['second_subtype'] = _(
                'This second sublevel does not belong to the selected subtype.'
            )

        for name in ('service', 'procedure', 'area', 'subtype', 'second_subtype'):
            if choices.is_other(getattr(self, name)) and not getattr(self, name + '_other', '').strip():
                errors[name + '_other'] = _('Especifique cuál.')

        valid_instances = choices.instances_for(self.service)
        if self.instance and valid_instances and self.instance not in valid_instances:
            errors['instance'] = _(
                'This stage does not belong to the selected service.'
            )

        if errors:
            raise ValidationError(errors)

    def __str__(self) -> str:
        return f'{self.client.display_identification} - {self.service}'

    class Meta(SoftDeleteModel.Meta):
        db_table = 'apps_project_case_manager_case'
        verbose_name = _('Case')
        verbose_name_plural = _('Cases')
        ordering = ['-updated']
        indexes = [
            models.Index(fields=['client', '-updated']),
        ]


#: El resultado del asunto (`CaseModel.outcome`) cambia la lectura de la cuota
#: litis con porcentaje: pendiente es una expectativa, ganada pasa a ser un
#: valor por cobrar y no ganada vale 0. Los honorarios fijos no dependen de el.
#: Estas reglas son el espejo en consulta de las propiedades de
#: `CaseFinanceModel` (`agreed`, `paid`, `expectation`): si se toca una, se
#: toca la otra.
_PENDING_OUTCOME = Q(case__outcome=choices.Outcome.PENDING)
_WON_OUTCOME = Q(case__outcome=choices.Outcome.WON)
_LOST_OUTCOME = Q(case__outcome=choices.Outcome.LOST)

#: Cuota litis cuyo valor esta cerrado: la de porcentaje 0 (valor fijo) y la
#: ganada, cuya expectativa ya es un derecho de cobro.
_CLOSED_CONTINGENCY = Q(mandate=choices.Mandate.CONTINGENCY) & (
    Q(contingency_percentage=0) | _WON_OUTCOME
)

#: Las reglas de categoria, sueltas para poder combinarlas: `debtors()` las
#: suma, `unclassified()` las resta. Una sola definicion por regla, para que el
#: cuadro y la red que lo cierra no puedan discrepar.
_DEBTOR = (
    Q(mandate=choices.Mandate.PAYMENT, agreed_fee__gt=F('paid_amount'))
    | (_CLOSED_CONTINGENCY & Q(contingency_value__gt=F('paid_amount')))
)
_EXPECTATION = Q(
    mandate=choices.Mandate.CONTINGENCY,
    contingency_percentage__gt=0,
    contingency_value__gt=0,
) & _PENDING_OUTCOME
#: Cuota litis con porcentaje perdida: no es expectativa, ni deuda, ni esta
#: «sin rellenar». Se conserva el valor para poder revertir, y cuenta como 0.
_LOST_CONTINGENCY = Q(
    mandate=choices.Mandate.CONTINGENCY, contingency_percentage__gt=0,
) & _LOST_OUTCOME
_PAID_IN_FULL = (
    Q(mandate=choices.Mandate.PAYMENT, agreed_fee__lte=F('paid_amount'))
    & (Q(agreed_fee__gt=0) | Q(paid_amount__gt=0))
) | (
    _CLOSED_CONTINGENCY
    & Q(contingency_value__lte=F('paid_amount'))
    & (Q(contingency_value__gt=0) | Q(paid_amount__gt=0))
)
_FIXED_NOT_OWED = (
    _CLOSED_CONTINGENCY & Q(contingency_value__lte=F('paid_amount'))
)


class CaseFinanceQuerySet(models.QuerySet):
    """
    Las preguntas del panel economico y del panel gerencial.

    Cada una vive aqui y no repartida por las vistas por la misma razon por la
    que `CaseModel.clean()` no vive en la plantilla: una regla que se repite
    en tres sitios acaba siendo tres reglas distintas.
    """

    def in_dashboard(self):
        """Los casos que el despacho decidio incluir en el panel economico."""
        return self.filter(show_in_dashboard=True, case__is_active=True)

    def debtors(self):
        """
        Quien debe dinero, hoy.

        Son dos cosas sumadas, y es la parte que mas se malentiende:
        `Honorarios fijos (abonos)` con saldo, **y** `Cuota litis` al 0 %, que no es
        una expectativa sino un valor fijo cerrado que aun no se ha cobrado.
        """
        return self.in_dashboard().filter(_DEBTOR)

    def expectations(self):
        """
        Lo que se espera ganar si los pleitos salen: `Cuota litis` sobre 0 %.

        No es dinero debido. Se ensena aparte **y ademas** se suma al
        pendiente potencial, tal como lo explica la propia pantalla.
        """
        return self.in_dashboard().filter(_EXPECTATION)

    # -- Las categorias del panel ------------------------------------------
    #
    # Un asunto tiene que caer en **alguna** categoria del panel, o desaparece
    # sin que nadie lo note. Cada regla vive aqui, como consulta, y el panel
    # solo las pinta; `unclassified()` es la red: lo que no encaja en ninguna
    # de las demas.

    def paid_in_full(self):
        """
        Pagados por completo: nada que cobrar y algo que ya entro.

        Modalidad de pago con el abono igual o mayor que lo pactado, y cuota
        litis al 0 % (valor fijo) con el valor cubierto. Se exige que haya
        cifra --pactada o pagada--: un asunto con todo a cero no esta
        «pagado», esta sin rellenar, y eso lo recoge `unclassified()`.
        """
        return self.in_dashboard().filter(_PAID_IN_FULL)

    def pro_bono(self):
        """Ad honorem: no hay dinero de por medio."""
        return self.in_dashboard().filter(mandate=choices.Mandate.PRO_BONO)

    def guardianship(self):
        """Curaduria: tampoco hay dinero."""
        return self.in_dashboard().filter(mandate=choices.Mandate.GUARDIANSHIP)

    def fixed_contingency(self):
        """
        Cuota litis al 0 % (valor fijo) que **no** esta en deudores.

        Es decir, la que no debe nada: cubierta o sin valor todavia. Las que
        deben salen en `debtors()`. Las cubiertas salen tambien en
        `paid_in_full()`: el cuadro lo justifica porque este es el de la
        modalidad, con su valor, y aquel el del estado de cobro.
        """
        return self.in_dashboard().filter(_FIXED_NOT_OWED)

    def unclassified(self):
        """
        En el panel pero sin encajar en ninguna categoria de arriba.

        Son los asuntos con la modalidad puesta y las cifras sin rellenar:
        una modalidad de pago con todo a cero, o una cuota litis sobre 0 %
        sin valor. Se ensenan aparte para que se completen, no para que
        desaparezcan.
        """
        return self.in_dashboard().exclude(
            _DEBTOR | _EXPECTATION | _PAID_IN_FULL | _FIXED_NOT_OWED
            | _LOST_CONTINGENCY
            | Q(mandate__in=(
                choices.Mandate.PRO_BONO, choices.Mandate.GUARDIANSHIP,
            ))
        )

    def hidden_from_dashboard(self):
        """Asuntos vigentes que el despacho marco «No incluir en panel»."""
        return self.filter(show_in_dashboard=False, case__is_active=True)

    def totals(self) -> dict[str, int]:
        """
        Las cifras de cabecera del panel gerencial, en una sola consulta.

        Reproduce `actualizarPanelGerencial()` del JavaScript:

        - **pactado**: lo cerrado (`Honorarios fijos (abonos)`, mas la cuota litis
          al 0 %, que es valor fijo).
        - **pagado**: lo que ya entro.
        - **saldo**: lo pactado que falta por cobrar.
        - **expectativa**: cuota litis sobre 0 %, que no es deuda.
        - **pendiente potencial** = saldo + expectativa.
        - **total proyectado** = pactado + expectativa.
        """
        zero = Value(0)
        rows = self.in_dashboard()

        payment = Q(mandate=choices.Mandate.PAYMENT)
        # «Fija» incluye la cuota litis ganada: ya es un valor por cobrar.
        fixed = _CLOSED_CONTINGENCY
        # Solo la que sigue pendiente es expectativa; la perdida cuenta 0.
        expectation = Q(
            mandate=choices.Mandate.CONTINGENCY, contingency_percentage__gt=0
        ) & _PENDING_OUTCOME

        aggregated = rows.aggregate(
            agreed_payment=Coalesce(
                Sum('agreed_fee', filter=payment), zero
            ),
            paid=Coalesce(Sum('paid_amount', filter=payment | fixed), zero),
            balance_payment=Coalesce(
                Sum(
                    Greatest(F('agreed_fee') - F('paid_amount'), zero),
                    filter=payment,
                ),
                zero,
            ),
            balance_fixed=Coalesce(
                Sum(Greatest(F('contingency_value') - F('paid_amount'), zero),
                    filter=fixed), zero,
            ),
            agreed_fixed=Coalesce(
                Sum('contingency_value', filter=fixed), zero
            ),
            expectation=Coalesce(
                Sum('contingency_value', filter=expectation), zero
            ),
        )

        agreed = aggregated['agreed_payment'] + aggregated['agreed_fixed']
        balance = aggregated['balance_payment'] + aggregated['balance_fixed']

        paid = aggregated['paid']
        expectation = aggregated['expectation']
        projected = agreed + expectation

        def share(value: int) -> float:
            """Que porcion del total proyectado es `value`, en tanto por cien."""
            return round(value * 100 / projected, 2) if projected else 0

        # Los tres tramos del anillo se miden sobre el **total proyectado**,
        # que es la suma de los tres: lo pagado, lo que falta por cobrar y la
        # expectativa. Es lo que hacia la pantalla aprobada, y no es lo mismo
        # que medir sobre lo pactado: un despacho con mucha cuota litis por
        # resolver tiene una tasa de recaudo baja aunque haya cobrado todo lo
        # cierto, y eso es precisamente lo que el anillo esta diciendo.
        #
        # El segundo tramo es **acumulado**: un `conic-gradient` no dibuja
        # anchos, dibuja cortes, asi que el corte de «por cobrar» va donde
        # termina, no donde empieza.
        return {
            'agreed': agreed,
            'paid': paid,
            'balance': balance,
            'expectation': expectation,
            'potential_pending': balance + expectation,
            'projected_total': projected,
            'collection_rate': round(share(paid)),
            'share_paid': share(paid),
            'share_balance': min(100, share(paid) + share(balance)),
        }

    def by_area(self) -> list[dict]:
        """
        Lo mismo, repartido por area, de mas a menos.

        Es la «Distribucion por area / tipo de caso» del panel aprobado, que
        el JavaScript armaba acumulando en un diccionario mientras recorria
        `localStorage`. Aqui es una consulta agrupada.

        Cada fila lleva `share`, el porcentaje que le toca del total
        proyectado, porque la barra se dibuja con el y calcularlo en la
        plantilla obligaria a un filtro de division que Django no trae.
        """
        zero = Value(0)

        payment = Q(mandate=choices.Mandate.PAYMENT)
        fixed = _CLOSED_CONTINGENCY
        expectation = Q(
            mandate=choices.Mandate.CONTINGENCY, contingency_percentage__gt=0
        ) & _PENDING_OUTCOME

        rows = (
            self.in_dashboard()
            .annotate(classification_area=models.Case(
                models.When(
                    case__service=choices.Service.JUDICIAL,
                    case__subtype__in=tuple(choices.CLASSIFICATION_TREE[choices.Service.JUDICIAL]),
                    then=F('case__subtype'),
                ),
                default=Coalesce(NullIf('case__area', Value('')),
                                 NullIf('case__subtype', Value('')), Value('')),
                output_field=models.CharField(),
            ))
            .values('classification_area')
            .annotate(
                agreed_payment=Coalesce(
                    Sum('agreed_fee', filter=payment), zero
                ),
                agreed_fixed=Coalesce(
                    Sum('contingency_value', filter=fixed), zero
                ),
                expectation=Coalesce(
                    Sum('contingency_value', filter=expectation), zero
                ),
            )
        )

        areas = [
            {
                'area': row['classification_area'] or _('No area recorded'),
                'total': (
                    row['agreed_payment']
                    + row['agreed_fixed']
                    + row['expectation']
                ),
            }
            for row in rows
        ]
        areas = [row for row in areas if row['total']]
        total = sum(row['total'] for row in areas)

        for row in areas:
            row['share'] = round(row['total'] * 100 / total) if total else 0

        return sorted(areas, key=lambda row: row['total'], reverse=True)


class LiveCaseRelatedManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(
            case__deleted_at__isnull=True, case__client__deleted_at__isnull=True,
        )


class CaseFinanceModel(TimeStampedModel):
    """
    El dinero de un caso: que se pacto, que entro y que falta.

    Va aparte de `CaseModel` a proposito. Son dos cosas con dos publicos: el
    expediente lo ve el cliente en el portal, y esto **no sale nunca de
    puertas adentro**. Separarlas hace que el serializador publico no pueda
    filtrar mal un campo que no tiene.

    Cuatro modalidades, y cada una usa columnas distintas:

    ===================  ==========================================
    Honorarios fijos     `agreed_fee` y `paid_amount`; debe la resta
    `Cuota litis` 0 %    `contingency_value` menos `paid_amount`: valor fijo
    `Cuota litis` > 0 %  `contingency_value`: expectativa, no es deuda
    `Ad honorem`         nada; no hay dinero
    `Curaduría`          nada; no hay dinero
    ===================  ==========================================
    """

    id = models.UUIDField(
        'ID',
        default=uuid.uuid4,
        unique=True,
        primary_key=True,
        serialize=False,
        editable=False
    )

    case = models.OneToOneField(
        CaseModel,
        on_delete=models.CASCADE,
        related_name='finance',
        verbose_name=_('case')
    )

    start_date = models.DateField(
        _('start date'),
        blank=True,
        null=True,
        help_text=_('Month and year the matter started.')
    )

    mandate = models.CharField(
        _('fee arrangement'),
        max_length=30,
        choices=choices.Mandate.choices
    )

    contingency_percentage = models.PositiveSmallIntegerField(
        _('contingency percentage'),
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text=_('0 means a closed fixed value, not a contingency.')
    )

    contingency_value = models.PositiveBigIntegerField(
        _('contingency value'),
        default=0
    )

    agreed_fee = models.PositiveBigIntegerField(
        _('agreed fee'),
        default=0
    )

    paid_amount = models.PositiveBigIntegerField(
        _('paid amount'),
        default=0
    )

    payment_history = models.JSONField('Historial de pagos', default=list, blank=True)

    show_in_dashboard = models.BooleanField(
        _('include in the financial dashboard'),
        default=True
    )

    objects = LiveCaseRelatedManager.from_queryset(CaseFinanceQuerySet)()

    @property
    def outcome(self) -> str:
        """El resultado del asunto (pendiente, ganado, no ganado)."""
        try:
            return self.case.outcome
        except CaseModel.DoesNotExist:
            # Un bloque que se valida antes de que su asunto exista.
            return choices.Outcome.PENDING

    @property
    def is_contingency_percentage(self) -> bool:
        """Cuota litis con porcentaje: la que depende del resultado."""
        return (
            self.mandate == choices.Mandate.CONTINGENCY
            and self.contingency_percentage > 0
        )

    @property
    def is_contingency_expectation(self) -> bool:
        """
        Si esta fila es una **expectativa** y no una deuda.

        La regla que mas facil se rompe del modulo: `Cuota litis` al 0 % no es
        cuota litis, es un valor fijo cerrado.

        El resultado del asunto la mueve: con el asunto **ganado** la
        expectativa pasa a ser un valor por cobrar (`agreed`), y **no ganado**
        vale 0. Solo `Pendiente` la deja como expectativa.
        """
        return (
            self.is_contingency_percentage
            and self.outcome == choices.Outcome.PENDING
        )

    @property
    def is_closed_contingency(self) -> bool:
        """
        Cuota litis con valor cerrado: fija (0 %) o con porcentaje ganado.
        """
        return self.mandate == choices.Mandate.CONTINGENCY and (
            not self.is_contingency_percentage
            or self.outcome == choices.Outcome.WON
        )

    @property
    def agreed(self) -> int:
        """
        Lo cerrado con el cliente. Una expectativa no esta cerrada, y una
        cuota litis no ganada tampoco: vale 0 (el valor guardado se conserva).
        """
        if self.mandate == choices.Mandate.PAYMENT:
            return self.agreed_fee
        if self.is_closed_contingency:
            return self.contingency_value
        return 0

    @property
    def paid(self) -> int:
        """Abonos de modalidades de pago y cuotas litis de valor cerrado."""
        if self.mandate == choices.Mandate.PAYMENT or self.is_closed_contingency:
            return self.paid_amount
        return 0

    @property
    def balance(self) -> int:
        """
        Lo que falta por cobrar. **No se guarda**: se calcula.

        Nunca es negativo: un abono mayor que lo pactado es un error de
        captura o un anticipo, y en ninguno de los dos casos el cliente pasa
        a tener saldo a favor en este panel.
        """
        return max(0, self.agreed - self.paid)

    @property
    def expectation(self) -> int:
        """
        Lo que se espera ganar si el pleito sale. No es deuda.

        Es 0 si el asunto ya se gano (pasa a ser saldo) o se perdio.
        """
        return self.contingency_value if self.is_contingency_expectation else 0

    @property
    def contingency_kind(self) -> str:
        """
        De que clase es la cuota litis: fija, por expectativa, ganada o no.

        Es la columna «Tipo cuota litis» del cuadro aprobado, y existe porque
        la misma modalidad significa dos cosas distintas segun el porcentaje.
        Quien lee el cuadro no tiene por que acordarse de esa regla; la
        columna se la dice.
        """
        if self.mandate != choices.Mandate.CONTINGENCY:
            return ''

        if not self.is_contingency_percentage:
            return _('FIXED')
        if self.outcome == choices.Outcome.WON:
            return _('WON')
        if self.outcome == choices.Outcome.LOST:
            return _('NOT WON')
        return _('BY EXPECTATION')

    @property
    def elapsed(self) -> str:
        """
        Cuanto lleva abierto el asunto, en anos y meses.

        En meses y no en dias: el campo de inicio es un mes --no se guarda el
        dia-- y decir «847 dias» sobre un dato que solo tiene precision de mes
        seria inventarse una exactitud que no hay.

        Se cuenta hasta hoy. Un inicio en el futuro --un error de captura-- da
        cero y no un negativo, que en la tabla se leeria como un asunto que
        empieza dentro de tres meses.
        """
        if not self.start_date:
            return '—'

        today = timezone.localdate()
        months = (
            (today.year - self.start_date.year) * 12
            + today.month - self.start_date.month
        )
        months = max(0, months)
        years, rest = divmod(months, 12)

        if years and rest:
            return _('%(years)s and %(months)s') % {
                'years': ngettext('%d year', '%d years', years) % years,
                'months': ngettext('%d month', '%d months', rest) % rest,
            }

        if years:
            return ngettext('%d year', '%d years', years) % years

        return ngettext('%d month', '%d months', months) % months

    def clean(self):
        """Que cada modalidad solo traiga las cifras que le corresponden."""
        from django.core.exceptions import ValidationError

        errors = {}

        if self.mandate in (choices.Mandate.PRO_BONO, choices.Mandate.GUARDIANSHIP):
            if self.agreed_fee or self.paid_amount or self.contingency_value:
                errors['mandate'] = _(
                    'This fee arrangement cannot carry any amount.'
                )

        if self.mandate == choices.Mandate.PAYMENT and self.contingency_value:
            errors['contingency_value'] = _(
                'Fixed fees do not carry a contingency value.'
            )

        if self.mandate == choices.Mandate.CONTINGENCY and self.agreed_fee:
            errors['agreed_fee'] = _('Una cuota litis no admite honorarios pactados.')
        if self.is_contingency_expectation and self.paid_amount:
            errors['paid_amount'] = _(
                'Solo la cuota litis de valor fijo o ganada admite abonos.')

        if errors:
            raise ValidationError(errors)

    def __str__(self) -> str:
        return f'{self.case} - {self.mandate}'

    class Meta:
        db_table = 'apps_project_case_manager_case_finance'
        verbose_name = _('Case finance')
        verbose_name_plural = _('Case finances')
        ordering = ['-updated']


class CaseNoteQuerySet(models.QuerySet):
    def for_client(self):
        """
        Las que el cliente puede ver en el portal, con las suyas primero.

        El filtro va en el queryset y no en la plantilla: una plantilla que no
        pinta algo lo ha recibido igualmente, y una nota interna puede decir
        cosas que no se le cuentan al cliente.

        El orden no es por fecha a secas: **las que le piden algo van
        arriba**, por recientes que sean las demas. Una peticion de documento
        por debajo de tres avisos informativos es una peticion que no se
        atiende, y ese es justo el caso en el que el asunto se queda parado
        esperando al cliente.
        """
        return self.filter(visible_to_client=True).annotate(
            pide_accion=models.Case(
                models.When(kind=choices.NoteKind.DOCUMENT, then=0),
                default=1,
                output_field=models.PositiveSmallIntegerField(),
            )
        ).order_by('pide_accion', '-created')


class CaseNoteModel(TimeStampedModel):
    """
    Una novedad del asunto, escrita para el cliente o para el despacho.

    Es lo que el portal no tenia y por eso el cliente llamaba: la pantalla
    ensenaba la etapa y nada mas, asi que un asunto parado tres meses porque
    un juzgado no responde y otro parado porque falta su cedula se veian
    exactamente igual.

    Dos campos deciden todo lo demas:

    - `visible_to_client` --- si sale en el portal. Hay notas que son para el
      expediente y no para el cliente.
    - `notified_at` --- cuando se le mando el correo, si se mando. Es una
      **fecha y no un booleano** porque interesa saber cuando se le dijo:
      «le avisamos» y «le avisamos el 3 de marzo» no valen lo mismo en una
      reclamacion.
    """

    id = models.UUIDField(
        'ID',
        default=uuid.uuid4,
        unique=True,
        primary_key=True,
        serialize=False,
        editable=False
    )

    case = models.ForeignKey(
        CaseModel,
        on_delete=models.CASCADE,
        related_name='notes',
        verbose_name=_('case')
    )

    kind = models.CharField(
        _('kind'),
        max_length=20,
        choices=choices.NoteKind.choices,
        default=choices.NoteKind.INFO
    )

    title = models.CharField(
        _('title'),
        max_length=200
    )

    body = models.TextField(
        _('body'),
        help_text=_(
            'The client reads this as written. Keep it plain and say what, '
            'if anything, they have to do.'
        )
    )

    visible_to_client = models.BooleanField(
        _('visible to the client'),
        default=True,
        help_text=_('Uncheck for notes that belong to the file, not to them.')
    )

    notified_at = models.DateTimeField(
        _('notified at'),
        blank=True,
        null=True,
        editable=False,
        help_text=_('When the client was emailed about this note, if ever.')
    )

    created_by = models.ForeignKey(
        'users.UserModel',
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name='case_notes',
        verbose_name=_('written by'),
        editable=False
    )

    objects = LiveCaseRelatedManager.from_queryset(CaseNoteQuerySet)()

    @property
    def style(self) -> dict:
        """El color y el icono con que se pinta, segun el tipo."""
        return choices.NOTE_STYLES.get(
            self.kind, choices.NOTE_STYLES[choices.NoteKind.INFO]
        )

    @property
    def needs_client_action(self) -> bool:
        """
        Si la nota le pide algo al cliente.

        Solo `DOCUMENT`. Sirve para que el portal la destaque por encima de
        las demas: una peticion perdida entre avisos es una peticion que no se
        atiende.
        """
        return self.kind == choices.NoteKind.DOCUMENT

    def __str__(self) -> str:
        return f'{self.get_kind_display()} - {self.title}'

    class Meta:
        db_table = 'apps_project_case_manager_case_note'
        verbose_name = _('Case note')
        verbose_name_plural = _('Case notes')
        ordering = ['-created']
        indexes = [
            models.Index(fields=['case', '-created']),
        ]


class PrivateMediaStorage(FileSystemStorage):
    """
    Disco fuera de `MEDIA_ROOT`, sin URL.

    El servidor web sirve `MEDIA_URL` sin pasar por Django: cualquier PDF que
    caiga ahi lo baja quien conozca o adivine la ruta. Los del paz y salvo
    --el original sin codigos y la copia-- solo deben salir por sus vistas, asi
    que viven en `PRIVATE_MEDIA_ROOT`, que no se publica, y este almacen no
    sabe construir una URL. Lee el ajuste en cada uso (no al importar) para
    que las pruebas puedan apuntarlo a una carpeta temporal.
    """

    @property
    def base_location(self):
        return settings.PRIVATE_MEDIA_ROOT

    @property
    def location(self):
        return os.path.abspath(self.base_location)

    def url(self, name):
        raise ValueError('Private files have no public URL.')


def paz_y_salvo_source_path(instance, filename):
    return f'paz_y_salvo/{instance.case_id}/{instance.pk}-source.pdf'


def paz_y_salvo_public_path(instance, filename):
    return f'paz_y_salvo/{instance.case_id}/{instance.pk}-public.pdf'


class PazYSalvoDocumentModel(TimeStampedModel):
    """
    Un paz y salvo emitido: **uno por autorizacion**.

    Se crea (PENDING) cuando el despacho autoriza el paz y salvo de un asunto y
    ya no cambia de fecha: `authorized_at` es la que va impresa. Lo certifica
    gea; aqui se guarda la copia distribuible y los datos de verificacion.
    Volver a autorizar tras revocar crea un documento nuevo.

    Solo puede haber uno vigente (no revocado) por asunto. Sin restricciones
    condicionales --MySQL no las tiene--: `active_slot` vale 1 mientras el
    documento esta vigente y NULL cuando se revoca, y una unicidad sobre
    (asunto, active_slot) deja repetir NULL pero no repetir 1.
    """

    class Status(models.TextChoices):
        PENDING = 'PENDING', _('Pending')
        CERTIFIED = 'CERTIFIED', _('Certified')
        FAILED = 'FAILED', _('Failed')
        REVOKED = 'REVOKED', _('Revoked')

    id = models.UUIDField(
        'ID',
        default=uuid.uuid4,
        unique=True,
        primary_key=True,
        serialize=False,
        editable=False
    )
    case = models.ForeignKey(
        CaseModel,
        on_delete=models.CASCADE,
        related_name='paz_y_salvo_documents',
        verbose_name=_('case'),
    )
    authorized_at = models.DateTimeField(_('authorized at'))
    reference_snapshot = models.CharField(
        _('reference'), max_length=255, blank=True)
    status = models.CharField(
        _('status'), max_length=12, choices=Status.choices,
        default=Status.PENDING, db_index=True)
    active_slot = models.PositiveSmallIntegerField(
        null=True, blank=True, editable=False)
    idempotency_key = models.CharField(
        _('idempotency key'), max_length=64, unique=True, editable=False)

    source_file = models.FileField(
        _('source file'), upload_to=paz_y_salvo_source_path,
        storage=PrivateMediaStorage(), max_length=255, blank=True)
    public_copy_file = models.FileField(
        _('distributable copy'), upload_to=paz_y_salvo_public_path,
        storage=PrivateMediaStorage(), max_length=255, blank=True)

    gea_document_id = models.CharField(
        _('gea document id'), max_length=64, blank=True)
    gea_code = models.CharField(_('gea code'), max_length=64, blank=True)
    verification_url = models.URLField(
        _('verification URL'), max_length=500, blank=True)
    source_hash = models.CharField(max_length=128, blank=True)
    public_copy_hash = models.CharField(max_length=128, blank=True)

    attempts = models.PositiveSmallIntegerField(_('attempts'), default=0)
    last_error = models.TextField(_('last error'), blank=True)
    certified_at = models.DateTimeField(
        _('certified at'), null=True, blank=True)
    revoked_at = models.DateTimeField(_('revoked at'), null=True, blank=True)
    gea_revoked = models.BooleanField(
        _('revocation sent to gea'), default=False)

    @property
    def short_case_id(self) -> str:
        return str(self.case_id)[:8]

    @property
    def valid_until(self):
        """
        Hasta cuando es valido, como minimo (`PAZ_Y_SALVO_MIN_VALIDITY_DAYS`).

        gea no devuelve caducidad, asi que se calcula aqui: desde que se
        certifico (o se autorizo, si aun no esta certificado) y, si el asunto
        esta archivado, nunca antes de la fecha de archivo mas esos dias.
        """
        days = timedelta(days=settings.PAZ_Y_SALVO_MIN_VALIDITY_DAYS)
        until = (self.certified_at or self.authorized_at) + days
        archived_at = self.case.archived_at
        if archived_at is not None:
            until = max(until, archived_at + days)
        return until

    @property
    def is_within_validity(self) -> bool:
        """Un documento vigente (no revocado) que aun no llego a su fecha."""
        return not self.is_revoked and timezone.now() < self.valid_until

    @property
    def is_certified(self) -> bool:
        return self.status == self.Status.CERTIFIED

    @property
    def is_revoked(self) -> bool:
        return self.status == self.Status.REVOKED

    @property
    def can_retry(self) -> bool:
        return self.status in (self.Status.PENDING, self.Status.FAILED)

    def save(self, *args, **kwargs):
        # El hueco de "vigente" sigue al estado; nadie lo toca a mano.
        self.active_slot = None if self.status == self.Status.REVOKED else 1
        update_fields = kwargs.get('update_fields')
        if update_fields is not None:
            kwargs['update_fields'] = set(update_fields) | {'active_slot'}
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'{self.short_case_id} - {self.get_status_display()}'

    class Meta:
        db_table = 'apps_project_case_manager_paz_y_salvo'
        verbose_name = _('Settlement letter document')
        verbose_name_plural = _('Settlement letter documents')
        ordering = ['-authorized_at']
        constraints = [
            models.UniqueConstraint(
                fields=['case', 'active_slot'],
                name='case_manager_one_active_paz_y_salvo',
            ),
        ]


auditlog.register(ClientModel, serialize_data=True)
auditlog.register(CaseModel, serialize_data=True)
auditlog.register(CaseFinanceModel, serialize_data=True)
auditlog.register(CaseNoteModel, serialize_data=True)
auditlog.register(PazYSalvoDocumentModel)
