import asyncio
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone, timedelta
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv


load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0)

# Configuración proporcionada para SEMAR.
AUTHORIZED_ROLE_ID = 1537908459406762176
PLATES_CHANNEL_ID = 1537908183513698355
PROMOTIONS_CHANNEL_ID = 1537908240090923058
SANCTIONS_CHANNEL_ID = 1537908310962077747
LOGS_CHANNEL_ID = 1537908199187808330
BACKUPS_CHANNEL_ID = LOGS_CHANNEL_ID
WORKDAY_REMINDER_HOURS = 8
WORKDAY_REMINDER_COOLDOWN_HOURS = 4

PLATES = [f"MA-{number:03d}" for number in range(1, 61)]
DATABASE = Path(__file__).with_name("semar.db")


class SemarBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)
        self.db = sqlite3.connect(DATABASE)
        self.db.row_factory = sqlite3.Row
        self.db_lock = asyncio.Lock()

    async def setup_hook(self) -> None:
        with closing(self.db.cursor()) as cursor:
            cursor.executescript(
                """
                CREATE TABLE IF NOT EXISTS plates (
                    plate TEXT PRIMARY KEY,
                    user_id INTEGER UNIQUE,
                    user_name TEXT
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sanctions (
                    user_id INTEGER PRIMARY KEY,
                    count INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS active_work_sessions (
                    user_id INTEGER PRIMARY KEY,
                    started_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS work_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL,
                    duration_seconds INTEGER NOT NULL,
                    report TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS action_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subject_user_id INTEGER,
                    action TEXT NOT NULL,
                    details TEXT NOT NULL,
                    actor_user_id INTEGER,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sanction_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    issuer_id INTEGER NOT NULL,
                    issued_at TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    removed_by_id INTEGER,
                    removed_at TEXT,
                    removal_reason TEXT
                );
                """
            )
            columns = {column[1] for column in cursor.execute("PRAGMA table_info(active_work_sessions)").fetchall()}
            if "last_reminded_at" not in columns:
                cursor.execute("ALTER TABLE active_work_sessions ADD COLUMN last_reminded_at TEXT")
            cursor.executemany("INSERT OR IGNORE INTO plates (plate) VALUES (?)", [(plate,) for plate in PLATES])
            self.db.commit()

        self.add_view(WorkdayPanel())
        self.add_view(AdminPanel())
        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            # Al trabajar con un servidor de pruebas, mantenemos los comandos solo
            # en ese servidor. Esto elimina los globales antiguos y evita duplicados.
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

    async def close(self) -> None:
        self.db.close()
        await super().close()


bot = SemarBot()


def is_authorized():
    async def predicate(interaction: discord.Interaction) -> bool:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            raise app_commands.CheckFailure("Este comando solo puede usarse dentro del servidor.")
        if any(role.id == AUTHORIZED_ROLE_ID for role in interaction.user.roles):
            return True
        raise app_commands.CheckFailure("No tienes el rol autorizado para usar este comando.")
    return app_commands.check(predicate)


async def get_text_channel(channel_id: int) -> discord.TextChannel:
    channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        raise RuntimeError(f"El canal {channel_id} no es un canal de texto.")
    return channel


async def log_action(title: str, description: str, color: discord.Color = discord.Color.blurple()) -> None:
    channel = await get_text_channel(LOGS_CHANNEL_ID)
    embed = discord.Embed(title=title, description=description, colour=color, timestamp=discord.utils.utcnow())
    await channel.send(embed=embed)


async def save_history(subject_user_id: int | None, action: str, details: str, actor_user_id: int | None) -> None:
    async with bot.db_lock:
        bot.db.execute(
            "INSERT INTO action_history (subject_user_id, action, details, actor_user_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (subject_user_id, action, details, actor_user_id, discord.utils.utcnow().isoformat()),
        )
        bot.db.commit()


def is_authorized_member(member: discord.abc.User) -> bool:
    return isinstance(member, discord.Member) and any(role.id == AUTHORIZED_ROLE_ID for role in member.roles)


class ConfirmationView(discord.ui.View):
    def __init__(self, requester_id: int, confirm_action) -> None:
        super().__init__(timeout=60)
        self.requester_id = requester_id
        self.confirm_action = confirm_action

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.requester_id:
            return True
        await interaction.response.send_message("Solo quien inició esta acción puede confirmarla.", ephemeral=True)
        return False

    @discord.ui.button(label="Confirmar", style=discord.ButtonStyle.danger, emoji="✅")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.confirm_action(interaction)
        self.stop()

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary, emoji="✖️")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Acción cancelada.", embed=None, view=None)
        self.stop()


def format_duration(total_seconds: int) -> str:
    hours, remainder = divmod(max(0, total_seconds), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}h {minutes:02d}m {seconds:02d}s"


def timestamp_tag(value: datetime, style: str = "f") -> str:
    return f"<t:{int(value.timestamp())}:{style}>"


async def plate_embed() -> discord.Embed:
    async with bot.db_lock:
        rows = bot.db.execute("SELECT plate, user_id, user_name FROM plates ORDER BY plate").fetchall()
    lines = []
    assigned = 0
    for row in rows:
        if row["user_id"]:
            assigned += 1
            lines.append(f"`{row['plate']}` — <@{row['user_id']}>")
        else:
            lines.append(f"`{row['plate']}` — Disponible")
    embed = discord.Embed(
        title="PLACAS SEMAR ⚓",
        description="\n".join(lines),
        colour=discord.Color.blue(),
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text=f"Ocupadas: {assigned}/{len(PLATES)} • Actualización automática")
    return embed


async def refresh_plate_message() -> None:
    channel = await get_text_channel(PLATES_CHANNEL_ID)
    async with bot.db_lock:
        row = bot.db.execute("SELECT value FROM settings WHERE key = 'plate_message_id'").fetchone()
    embed = await plate_embed()
    message = None
    if row:
        try:
            message = await channel.fetch_message(int(row["value"]))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            message = None
    if message:
        await message.edit(embed=embed)
    else:
        message = await channel.send(embed=embed)
        async with bot.db_lock:
            bot.db.execute(
                "INSERT INTO settings (key, value) VALUES ('plate_message_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(message.id),),
            )
            bot.db.commit()


@bot.event
async def on_ready() -> None:
    print(f"Conectado como {bot.user}.")
    try:
        await refresh_plate_message()
    except Exception as error:
        print(f"No se pudo actualizar el embed de placas: {error}")
    if not workday_reminders.is_running():
        workday_reminders.start()
    if not automatic_backup.is_running():
        automatic_backup.start()


@bot.tree.command(name="dar-placa", description="Asigna una placa SEMAR a un usuario.")
@app_commands.describe(usuario="Persona que recibirá la placa", placa="Placa a asignar")
@is_authorized()
async def give_plate(interaction: discord.Interaction, usuario: discord.Member, placa: str) -> None:
    plate = placa.strip().upper()
    if plate not in PLATES:
        await interaction.response.send_message("Esa placa no existe. Usa una entre MA-001 y MA-060.", ephemeral=True)
        return
    async with bot.db_lock:
        current = bot.db.execute("SELECT user_id FROM plates WHERE plate = ?", (plate,)).fetchone()
        owned = bot.db.execute("SELECT plate FROM plates WHERE user_id = ?", (usuario.id,)).fetchone()
        if current["user_id"]:
            await interaction.response.send_message(f"La placa **{plate}** ya está ocupada.", ephemeral=True)
            return
        if owned:
            await interaction.response.send_message(f"{usuario.mention} ya tiene la placa **{owned['plate']}**.", ephemeral=True)
            return
        bot.db.execute("UPDATE plates SET user_id = ?, user_name = ? WHERE plate = ?", (usuario.id, str(usuario), plate))
        bot.db.commit()
    await refresh_plate_message()
    await interaction.response.send_message(f"Placa **{plate}** asignada a {usuario.mention}.", ephemeral=True)
    await log_action("Placa asignada", f"**{plate}** → {usuario.mention}\nRealizado por: {interaction.user.mention}", discord.Color.green())
    await save_history(usuario.id, "Placa asignada", plate, interaction.user.id)


@bot.tree.command(name="quitar-placa", description="Retira la placa asignada a un usuario.")
@app_commands.describe(usuario="Persona a quien se le retirará la placa")
@is_authorized()
async def remove_plate(interaction: discord.Interaction, usuario: discord.Member) -> None:
    async with bot.db_lock:
        row = bot.db.execute("SELECT plate FROM plates WHERE user_id = ?", (usuario.id,)).fetchone()
        if not row:
            await interaction.response.send_message(f"{usuario.mention} no tiene una placa asignada.", ephemeral=True)
            return
        plate = row["plate"]

    async def confirm(button_interaction: discord.Interaction) -> None:
        async with bot.db_lock:
            bot.db.execute("UPDATE plates SET user_id = NULL, user_name = NULL WHERE plate = ? AND user_id = ?", (plate, usuario.id))
            bot.db.commit()
        await refresh_plate_message()
        await log_action("Placa retirada", f"**{plate}** ← {usuario.mention}\nRealizado por: {button_interaction.user.mention}", discord.Color.orange())
        await save_history(usuario.id, "Placa retirada", plate, button_interaction.user.id)
        await button_interaction.response.edit_message(content=f"Placa **{plate}** retirada de {usuario.mention}.", embed=None, view=None)

    await interaction.response.send_message(
        f"¿Confirmas retirar la placa **{plate}** de {usuario.mention}?",
        ephemeral=True,
        view=ConfirmationView(interaction.user.id, confirm),
    )


async def rank_announcement(interaction: discord.Interaction, usuario: discord.Member, rango_viejo: str, rango_nuevo: str, encargado: discord.Member, is_promotion: bool) -> None:
    action = "ASCENSO" if is_promotion else "DESCENSO"
    colour = discord.Color.green() if is_promotion else discord.Color.red()
    embed = discord.Embed(title=f"{action} SEMAR", colour=colour, timestamp=discord.utils.utcnow())
    embed.add_field(name="Usuario", value=usuario.mention, inline=False)
    embed.add_field(name="Rango anterior", value=rango_viejo, inline=True)
    embed.add_field(name="Nuevo rango", value=rango_nuevo, inline=True)
    embed.add_field(name="Encargado", value=encargado.mention, inline=False)
    channel = await get_text_channel(PROMOTIONS_CHANNEL_ID)
    await channel.send(embed=embed)
    await interaction.response.send_message(f"Anuncio de {action.lower()} enviado.", ephemeral=True)
    await log_action(action.title(), f"Usuario: {usuario.mention}\n{rango_viejo} → {rango_nuevo}\nEncargado: {encargado.mention}", colour)
    await save_history(usuario.id, action.title(), f"{rango_viejo} → {rango_nuevo}; encargado: {encargado}", interaction.user.id)


@bot.tree.command(name="ascender", description="Publica un anuncio de ascenso; no modifica roles.")
@is_authorized()
async def promote(interaction: discord.Interaction, usuario: discord.Member, rango_viejo: str, rango_nuevo: str, encargado: discord.Member) -> None:
    await rank_announcement(interaction, usuario, rango_viejo, rango_nuevo, encargado, True)


@bot.tree.command(name="descender", description="Publica un anuncio de descenso; no modifica roles.")
@is_authorized()
async def demote(interaction: discord.Interaction, usuario: discord.Member, rango_viejo: str, rango_nuevo: str, encargado: discord.Member) -> None:
    await rank_announcement(interaction, usuario, rango_viejo, rango_nuevo, encargado, False)


@bot.tree.command(name="sancionar", description="Registra una sanción y actualiza el conteo del usuario.")
@is_authorized()
async def sanction(interaction: discord.Interaction, usuario: discord.Member, razon: str, encargado: discord.Member) -> None:
    async def confirm(button_interaction: discord.Interaction) -> None:
        async with bot.db_lock:
            bot.db.execute("INSERT INTO sanctions (user_id, count) VALUES (?, 1) ON CONFLICT(user_id) DO UPDATE SET count = count + 1", (usuario.id,))
            bot.db.execute(
                "INSERT INTO sanction_records (user_id, reason, issuer_id, issued_at) VALUES (?, ?, ?, ?)",
                (usuario.id, razon, encargado.id, discord.utils.utcnow().isoformat()),
            )
            count = bot.db.execute("SELECT count FROM sanctions WHERE user_id = ?", (usuario.id,)).fetchone()["count"]
            bot.db.commit()
        embed = discord.Embed(title="SANCIÓN SEMAR", colour=discord.Color.red(), timestamp=discord.utils.utcnow())
        embed.add_field(name="Usuario", value=usuario.mention, inline=False)
        embed.add_field(name="Razón", value=razon, inline=False)
        embed.add_field(name="Encargado", value=encargado.mention, inline=True)
        embed.add_field(name="Sanciones acumuladas", value=str(count), inline=True)
        channel = await get_text_channel(SANCTIONS_CHANNEL_ID)
        await channel.send(embed=embed)
        await log_action("Sanción aplicada", f"Usuario: {usuario.mention}\nRazón: {razon}\nEncargado: {encargado.mention}\nTotal: **{count}**", discord.Color.red())
        await save_history(usuario.id, "Sanción aplicada", f"{razon}; encargado: {encargado}", button_interaction.user.id)
        await button_interaction.response.edit_message(content=f"Sanción registrada. Total de {usuario.mention}: **{count}**.", embed=None, view=None)

    await interaction.response.send_message(
        f"¿Confirmas sancionar a {usuario.mention}?\n**Razón:** {razon}\n**Encargado:** {encargado.mention}",
        ephemeral=True,
        view=ConfirmationView(interaction.user.id, confirm),
    )


@bot.tree.command(name="retirar-sancion", description="Retira una sanción del conteo de un usuario.")
@is_authorized()
async def remove_sanction(interaction: discord.Interaction, usuario: discord.Member, encargado: discord.Member) -> None:
    async with bot.db_lock:
        row = bot.db.execute("SELECT count FROM sanctions WHERE user_id = ?", (usuario.id,)).fetchone()
        if not row or row["count"] <= 0:
            await interaction.response.send_message(f"{usuario.mention} no tiene sanciones activas.", ephemeral=True)
            return

    async def confirm(button_interaction: discord.Interaction) -> None:
        async with bot.db_lock:
            current = bot.db.execute("SELECT count FROM sanctions WHERE user_id = ?", (usuario.id,)).fetchone()
            if not current or current["count"] <= 0:
                await button_interaction.response.edit_message(content="La sanción ya no está disponible para retirar.", embed=None, view=None)
                return
            count = current["count"] - 1
            bot.db.execute("UPDATE sanctions SET count = ? WHERE user_id = ?", (count, usuario.id))
            record = bot.db.execute("SELECT id FROM sanction_records WHERE user_id = ? AND active = 1 ORDER BY id DESC LIMIT 1", (usuario.id,)).fetchone()
            if record:
                bot.db.execute(
                    "UPDATE sanction_records SET active = 0, removed_by_id = ?, removed_at = ?, removal_reason = ? WHERE id = ?",
                    (encargado.id, discord.utils.utcnow().isoformat(), "Retirada por comando", record["id"]),
                )
            bot.db.commit()
        embed = discord.Embed(title="SANCIÓN RETIRADA", colour=discord.Color.green(), timestamp=discord.utils.utcnow())
        embed.add_field(name="Usuario", value=usuario.mention, inline=False)
        embed.add_field(name="Encargado", value=encargado.mention, inline=True)
        embed.add_field(name="Sanciones restantes", value=str(count), inline=True)
        channel = await get_text_channel(SANCTIONS_CHANNEL_ID)
        await channel.send(embed=embed)
        await log_action("Sanción retirada", f"Usuario: {usuario.mention}\nEncargado: {encargado.mention}\nTotal restante: **{count}**", discord.Color.green())
        await save_history(usuario.id, "Sanción retirada", f"encargado: {encargado}", button_interaction.user.id)
        await button_interaction.response.edit_message(content=f"Sanción retirada. Total de {usuario.mention}: **{count}**.", embed=None, view=None)

    await interaction.response.send_message(
        f"¿Confirmas retirar una sanción a {usuario.mention}?",
        ephemeral=True,
        view=ConfirmationView(interaction.user.id, confirm),
    )


async def start_workday_action(interaction: discord.Interaction) -> None:
    now = discord.utils.utcnow()
    async with bot.db_lock:
        active = bot.db.execute(
            "SELECT started_at FROM active_work_sessions WHERE user_id = ?", (interaction.user.id,)
        ).fetchone()
        if active:
            started = datetime.fromisoformat(active["started_at"])
            elapsed = int((now - started).total_seconds())
            await interaction.response.send_message(
                f"Ya tienes una jornada activa desde {timestamp_tag(started)}.\n"
                f"Tiempo transcurrido: **{format_duration(elapsed)}**.",
                ephemeral=True,
            )
            return
        bot.db.execute(
            "INSERT INTO active_work_sessions (user_id, started_at) VALUES (?, ?)",
            (interaction.user.id, now.isoformat()),
        )
        bot.db.commit()
    await interaction.response.send_message(
        f"Jornada iniciada a las {timestamp_tag(now)}. Usa `/mi-jornada` para consultar el cronómetro.",
        ephemeral=True,
    )
    await log_action("Jornada iniciada", f"Usuario: {interaction.user.mention}\nInicio: {timestamp_tag(now)}", discord.Color.blue())
    await save_history(interaction.user.id, "Jornada iniciada", "", interaction.user.id)


async def show_workday_action(interaction: discord.Interaction) -> None:
    now = discord.utils.utcnow()
    async with bot.db_lock:
        active = bot.db.execute(
            "SELECT started_at FROM active_work_sessions WHERE user_id = ?", (interaction.user.id,)
        ).fetchone()
    if not active:
        await interaction.response.send_message("No tienes una jornada activa. Usa `/iniciar-jornada` para comenzar.", ephemeral=True)
        return
    started = datetime.fromisoformat(active["started_at"])
    elapsed = int((now - started).total_seconds())
    embed = discord.Embed(title="CRONÓMETRO DE JORNADA", colour=discord.Color.blue())
    embed.add_field(name="Inicio", value=timestamp_tag(started), inline=True)
    embed.add_field(name="Tiempo trabajado", value=f"**{format_duration(elapsed)}**", inline=True)
    embed.set_footer(text="El tiempo continúa corriendo hasta que cierres la jornada.")
    await interaction.response.send_message(embed=embed, ephemeral=True)


async def end_workday_action(interaction: discord.Interaction, reporte: str) -> None:
    now = discord.utils.utcnow()
    async with bot.db_lock:
        active = bot.db.execute(
            "SELECT started_at FROM active_work_sessions WHERE user_id = ?", (interaction.user.id,)
        ).fetchone()
        if not active:
            await interaction.response.send_message("No tienes una jornada activa que finalizar.", ephemeral=True)
            return
        started = datetime.fromisoformat(active["started_at"])
        elapsed = max(0, int((now - started).total_seconds()))
        bot.db.execute("DELETE FROM active_work_sessions WHERE user_id = ?", (interaction.user.id,))
        bot.db.execute(
            "INSERT INTO work_reports (user_id, started_at, ended_at, duration_seconds, report) VALUES (?, ?, ?, ?, ?)",
            (interaction.user.id, started.isoformat(), now.isoformat(), elapsed, reporte),
        )
        bot.db.commit()
    embed = discord.Embed(title="REPORTE DE JORNADA", colour=discord.Color.green(), timestamp=now)
    embed.add_field(name="Usuario", value=interaction.user.mention, inline=False)
    embed.add_field(name="Inicio", value=timestamp_tag(started), inline=True)
    embed.add_field(name="Fin", value=timestamp_tag(now), inline=True)
    embed.add_field(name="Tiempo trabajado", value=f"**{format_duration(elapsed)}**", inline=False)
    embed.add_field(name="Reporte", value=reporte, inline=False)
    channel = await get_text_channel(LOGS_CHANNEL_ID)
    await channel.send(embed=embed)
    await interaction.response.send_message(
        f"Jornada finalizada. Tiempo registrado: **{format_duration(elapsed)}**. Tu reporte se publicó en logs.",
        ephemeral=True,
    )
    await save_history(interaction.user.id, "Jornada finalizada", f"{format_duration(elapsed)} — {reporte}", interaction.user.id)


async def request_workday_end_confirmation(interaction: discord.Interaction, reporte: str) -> None:
    async with bot.db_lock:
        active = bot.db.execute("SELECT started_at FROM active_work_sessions WHERE user_id = ?", (interaction.user.id,)).fetchone()
    if not active:
        await interaction.response.send_message("No tienes una jornada activa que finalizar.", ephemeral=True)
        return
    started = datetime.fromisoformat(active["started_at"])
    elapsed = int((discord.utils.utcnow() - started).total_seconds())

    async def confirm(button_interaction: discord.Interaction) -> None:
        await end_workday_action(button_interaction, reporte)

    await interaction.response.send_message(
        f"¿Confirmas cerrar tu jornada?\nTiempo registrado: **{format_duration(elapsed)}**\nReporte: {reporte}",
        ephemeral=True,
        view=ConfirmationView(interaction.user.id, confirm),
    )


def workday_panel_embed() -> discord.Embed:
    embed = discord.Embed(
        title="PANEL DE JORNADA ⚓",
        description="Usa los botones de abajo para registrar tu servicio.",
        colour=discord.Color.blue(),
    )
    embed.add_field(
        name="📥 Ingreso a Servicio",
        value="Presiónalo al iniciar. El cronómetro comienza automáticamente.",
        inline=False,
    )
    embed.add_field(
        name="⏱️ Mi cronómetro",
        value="Consulta en cualquier momento cuánto llevas trabajando.",
        inline=False,
    )
    embed.add_field(
        name="📤 Salida de Servicio",
        value="Al terminar, presiona el botón, escribe las actividades realizadas y envía tu reporte.",
        inline=False,
    )
    embed.set_footer(text="No cierres tu jornada sin enviar el reporte final.")
    return embed


class WorkdayReportModal(discord.ui.Modal, title="Reporte de jornada"):
    reporte = discord.ui.TextInput(
        label="Actividades realizadas",
        placeholder="Ejemplo: Supervisión de zona, patrullaje y atención a reportes.",
        style=discord.TextStyle.paragraph,
        max_length=1000,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await request_workday_end_confirmation(interaction, self.reporte.value)


class WorkdayPanel(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="Ingreso a Servicio", style=discord.ButtonStyle.success, emoji="📥", custom_id="semar:workday:start")
    async def start_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await start_workday_action(interaction)

    @discord.ui.button(label="Salida de Servicio", style=discord.ButtonStyle.danger, emoji="📤", custom_id="semar:workday:end")
    async def end_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(WorkdayReportModal())

    @discord.ui.button(label="Mi cronómetro", style=discord.ButtonStyle.primary, emoji="⏱️", custom_id="semar:workday:timer")
    async def timer_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await show_workday_action(interaction)


@bot.tree.command(name="crear-panel-jornada", description="Publica el panel de control de jornadas en el canal de logs.")
@is_authorized()
async def create_workday_panel(interaction: discord.Interaction) -> None:
    channel = await get_text_channel(LOGS_CHANNEL_ID)
    await channel.send(embed=workday_panel_embed(), view=WorkdayPanel())
    await interaction.response.send_message("Panel de jornada publicado en el canal de logs.", ephemeral=True)
    await log_action("Panel de jornada publicado", f"Publicado por: {interaction.user.mention}", discord.Color.blue())


@bot.tree.command(name="iniciar-jornada", description="Inicia tu cronómetro de jornada.")
@app_commands.guild_only()
async def start_workday(interaction: discord.Interaction) -> None:
    await start_workday_action(interaction)


@bot.tree.command(name="mi-jornada", description="Muestra el tiempo de tu jornada actual.")
@app_commands.guild_only()
async def my_workday(interaction: discord.Interaction) -> None:
    await show_workday_action(interaction)


@bot.tree.command(name="terminar-jornada", description="Finaliza tu jornada y publica el reporte.")
@app_commands.describe(reporte="Resumen de las actividades realizadas durante la jornada")
@app_commands.guild_only()
async def end_workday(interaction: discord.Interaction, reporte: app_commands.Range[str, 1, 1000]) -> None:
    await request_workday_end_confirmation(interaction, reporte)


@bot.tree.command(name="ver-jornada", description="Consulta el cronómetro activo de un usuario.")
@app_commands.describe(usuario="Usuario cuya jornada quieres consultar")
@is_authorized()
async def view_workday(interaction: discord.Interaction, usuario: discord.Member) -> None:
    now = discord.utils.utcnow()
    async with bot.db_lock:
        active = bot.db.execute(
            "SELECT started_at FROM active_work_sessions WHERE user_id = ?", (usuario.id,)
        ).fetchone()
    if not active:
        await interaction.response.send_message(f"{usuario.mention} no tiene una jornada activa.", ephemeral=True)
        return
    started = datetime.fromisoformat(active["started_at"])
    elapsed = int((now - started).total_seconds())
    await interaction.response.send_message(
        f"**Jornada de {usuario.display_name}**\nInicio: {timestamp_tag(started)}\n"
        f"Tiempo trabajado: **{format_duration(elapsed)}**",
        ephemeral=True,
    )


@bot.tree.command(name="resumen-jornadas", description="Muestra las horas trabajadas por periodo.")
@app_commands.describe(usuario="Usuario a consultar", periodo="Periodo del resumen")
@app_commands.choices(periodo=[
    app_commands.Choice(name="Últimos 7 días", value="semana"),
    app_commands.Choice(name="Últimos 30 días", value="mes"),
])
@is_authorized()
async def workday_summary(interaction: discord.Interaction, usuario: discord.Member, periodo: app_commands.Choice[str]) -> None:
    days = 7 if periodo.value == "semana" else 30
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    async with bot.db_lock:
        row = bot.db.execute(
            "SELECT COUNT(*) AS sessions, COALESCE(SUM(duration_seconds), 0) AS seconds FROM work_reports "
            "WHERE user_id = ? AND ended_at >= ?", (usuario.id, cutoff)
        ).fetchone()
    embed = discord.Embed(title=f"RESUMEN DE JORNADAS — {periodo.name.upper()}", colour=discord.Color.blue())
    embed.add_field(name="Usuario", value=usuario.mention, inline=False)
    embed.add_field(name="Jornadas cerradas", value=str(row["sessions"]), inline=True)
    embed.add_field(name="Tiempo total", value=f"**{format_duration(row['seconds'])}**", inline=True)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="historial", description="Consulta el historial reciente de un usuario.")
@app_commands.describe(usuario="Usuario a consultar")
@is_authorized()
async def user_history(interaction: discord.Interaction, usuario: discord.Member) -> None:
    async with bot.db_lock:
        rows = bot.db.execute(
            "SELECT action, details, actor_user_id, created_at FROM action_history WHERE subject_user_id = ? "
            "ORDER BY id DESC LIMIT 10", (usuario.id,)
        ).fetchall()
    if not rows:
        await interaction.response.send_message(f"No hay historial guardado para {usuario.mention}.", ephemeral=True)
        return
    lines = []
    for row in rows:
        date = datetime.fromisoformat(row["created_at"])
        details = f" — {row['details']}" if row["details"] else ""
        actor = f" · <@{row['actor_user_id']}>" if row["actor_user_id"] else ""
        lines.append(f"• {timestamp_tag(date, 'd')} **{row['action']}**{details}{actor}")
    embed = discord.Embed(title=f"HISTORIAL — {usuario.display_name}", description="\n".join(lines), colour=discord.Color.blurple())
    embed.set_footer(text="Muestra los últimos 10 movimientos guardados.")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="historial-sanciones", description="Consulta las sanciones detalladas de un usuario.")
@app_commands.describe(usuario="Usuario a consultar")
@is_authorized()
async def sanction_history(interaction: discord.Interaction, usuario: discord.Member) -> None:
    async with bot.db_lock:
        rows = bot.db.execute(
            "SELECT id, reason, issuer_id, issued_at, active, removed_by_id, removed_at FROM sanction_records "
            "WHERE user_id = ? ORDER BY id DESC LIMIT 10", (usuario.id,)
        ).fetchall()
        legacy = bot.db.execute("SELECT count FROM sanctions WHERE user_id = ?", (usuario.id,)).fetchone()
    lines = []
    for row in rows:
        status = "🟢 Activa" if row["active"] else "⚪ Retirada"
        issued = timestamp_tag(datetime.fromisoformat(row["issued_at"]), "d")
        lines.append(f"{status} `#{row['id']}` — {row['reason']}\n{issued} · Encargado: <@{row['issuer_id']}>")
    if not lines:
        lines.append("No hay sanciones detalladas registradas todavía.")
    total = legacy["count"] if legacy else 0
    embed = discord.Embed(title=f"SANCIONES — {usuario.display_name}", description="\n".join(lines), colour=discord.Color.red())
    embed.set_footer(text=f"Conteo activo actual: {total}")
    await interaction.response.send_message(embed=embed, ephemeral=True)


async def create_database_backup() -> Path:
    destination_path = DATABASE.with_name("semar-latest-backup.db")
    async with bot.db_lock:
        destination = sqlite3.connect(destination_path)
        try:
            bot.db.backup(destination)
        finally:
            destination.close()
    return destination_path


@bot.tree.command(name="crear-respaldo", description="Crea y envía un respaldo de la base de datos.")
@is_authorized()
async def manual_backup(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True, thinking=True)
    backup = await create_database_backup()
    channel = await get_text_channel(BACKUPS_CHANNEL_ID)
    await channel.send("💾 Respaldo manual de SEMAR", file=discord.File(backup, filename="semar-backup.db"))
    await interaction.followup.send("Respaldo enviado al canal de logs.", ephemeral=True)
    await save_history(None, "Respaldo manual", "", interaction.user.id)


async def admin_summary_embed() -> discord.Embed:
    async with bot.db_lock:
        assigned = bot.db.execute("SELECT COUNT(*) AS total FROM plates WHERE user_id IS NOT NULL").fetchone()["total"]
        active_work = bot.db.execute("SELECT COUNT(*) AS total FROM active_work_sessions").fetchone()["total"]
        sanctions = bot.db.execute("SELECT COALESCE(SUM(count), 0) AS total FROM sanctions").fetchone()["total"]
    embed = discord.Embed(title="PANEL DE ADMINISTRACIÓN SEMAR", colour=discord.Color.dark_teal())
    embed.add_field(name="Placas ocupadas", value=f"{assigned}/{len(PLATES)}", inline=True)
    embed.add_field(name="Jornadas activas", value=str(active_work), inline=True)
    embed.add_field(name="Sanciones activas", value=str(sanctions), inline=True)
    embed.set_footer(text="Usa los botones para consultar el estado actual.")
    return embed


class AdminPanel(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if is_authorized_member(interaction.user):
            return True
        await interaction.response.send_message("No tienes el rol autorizado para usar este panel.", ephemeral=True)
        return False

    @discord.ui.button(label="Resumen", style=discord.ButtonStyle.primary, emoji="📊", custom_id="semar:admin:summary")
    async def summary_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(embed=await admin_summary_embed(), ephemeral=True)

    @discord.ui.button(label="En jornada", style=discord.ButtonStyle.success, emoji="⏱️", custom_id="semar:admin:work")
    async def work_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        async with bot.db_lock:
            rows = bot.db.execute("SELECT user_id, started_at FROM active_work_sessions ORDER BY started_at LIMIT 20").fetchall()
        description = "\n".join(f"• <@{row['user_id']}> desde {timestamp_tag(datetime.fromisoformat(row['started_at']), 'R')}" for row in rows) or "No hay jornadas activas."
        await interaction.response.send_message(embed=discord.Embed(title="JORNADAS ACTIVAS", description=description, colour=discord.Color.green()), ephemeral=True)

    @discord.ui.button(label="Placas", style=discord.ButtonStyle.secondary, emoji="⚓", custom_id="semar:admin:plates")
    async def plates_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        async with bot.db_lock:
            rows = bot.db.execute("SELECT plate FROM plates WHERE user_id IS NULL ORDER BY plate").fetchall()
        available = ", ".join(row["plate"] for row in rows) or "Ninguna"
        await interaction.response.send_message(f"**Placas disponibles ({len(rows)}):**\n{available}", ephemeral=True)


@bot.tree.command(name="crear-panel-admin", description="Publica el panel de administración en el canal de logs.")
@is_authorized()
async def create_admin_panel(interaction: discord.Interaction) -> None:
    channel = await get_text_channel(LOGS_CHANNEL_ID)
    await channel.send(embed=await admin_summary_embed(), view=AdminPanel())
    await interaction.response.send_message("Panel de administración publicado en logs.", ephemeral=True)


@tasks.loop(minutes=30)
async def workday_reminders() -> None:
    now = discord.utils.utcnow()
    threshold = now.timestamp() - (WORKDAY_REMINDER_HOURS * 3600)
    cooldown = now.timestamp() - (WORKDAY_REMINDER_COOLDOWN_HOURS * 3600)
    async with bot.db_lock:
        rows = bot.db.execute("SELECT user_id, started_at, last_reminded_at FROM active_work_sessions").fetchall()
    for row in rows:
        started = datetime.fromisoformat(row["started_at"])
        previous = datetime.fromisoformat(row["last_reminded_at"]).timestamp() if row["last_reminded_at"] else 0
        if started.timestamp() > threshold or previous > cooldown:
            continue
        user = bot.get_user(row["user_id"])
        if user:
            try:
                await user.send(f"⏱️ Tu jornada lleva más de {WORKDAY_REMINDER_HOURS} horas activa. Recuerda cerrarla con tu reporte cuando termines.")
            except discord.Forbidden:
                pass
        async with bot.db_lock:
            bot.db.execute("UPDATE active_work_sessions SET last_reminded_at = ? WHERE user_id = ?", (now.isoformat(), row["user_id"]))
            bot.db.commit()


@tasks.loop(hours=24)
async def automatic_backup() -> None:
    try:
        backup = await create_database_backup()
        channel = await get_text_channel(BACKUPS_CHANNEL_ID)
        await channel.send("💾 Respaldo automático diario de SEMAR", file=discord.File(backup, filename="semar-backup.db"))
    except Exception as error:
        print(f"No se pudo crear el respaldo automático: {error}")


@bot.tree.error
async def on_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        message = str(error) or "No tienes permiso para usar este comando."
    else:
        print(f"Error en comando: {error}")
        message = "Ocurrió un error al ejecutar el comando. Revisa que el bot tenga permisos en los canales configurados."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("Falta DISCORD_TOKEN. Crea el archivo .env a partir de .env.example.")
    bot.run(TOKEN)
