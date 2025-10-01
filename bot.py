# bot_musica.py
import discord
from discord import app_commands
from discord.ext import commands
import yt_dlp
import asyncio
import collections
import sys
import os
import functools
from concurrent.futures import ThreadPoolExecutor
import time
import re
import spotipy
from spotipy.oauth2 import SpotifyClientCredentials
import random

class AgeRestrictionError(yt_dlp.utils.DownloadError):
    def __init__(self, original_query, underlying_exception):
        super().__init__(str(underlying_exception))
        self.original_query = original_query

# --- Configuração ---
TOKEN = "SEU_TOKEN_AQUI"
SLASH_COMMAND_PREFIX = "/"

# --- Configuração do Spotify (Substitua com suas credenciais) ---
SPOTIPY_CLIENT_ID = "SEU_SPOTIPY_CLIENT_ID"
SPOTIPY_CLIENT_SECRET = "SEU_SPOTIPY_CLIENT_SECRET"

YDL_OPTS_DEFAULT = {
    'format': 'bestaudio/best',
    'noplaylist': True,
    'quiet': True,
    'no_warnings': True,
    'default_search': 'ytsearch1:',
    'source_address': '0.0.0.0',
    'ignoreerrors': True,
    'cookiefile': 'cookies.txt',
}

# Opções do FFmpeg com equalizador para grave em 60Hz
FFMPEG_OPTS = {
    'before_options': (
        '-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 '
        '-reconnect_on_network_error 1 -reconnect_on_http_error 4xx,5xx'
    ),
    'options': '-vn -af "equalizer=f=60:width_type=h:width=60:g=5"'
}

FFMPEG_OPTS_LOCAL = {
    'before_options': '-analyzeduration 0 -probesize 32k',
    'options': '-vn'
}

class PlayerControlsView(discord.ui.View):
    def __init__(self, music_cog, guild_id: int, show_shuffle_button: bool = False):
        super().__init__(timeout=None)
        self.music_cog = music_cog
        self.guild_id = guild_id

        # Linha 1
        self.add_item(PreviousButton(self.music_cog, self.guild_id, custom_id=f"music_cog_previous_{guild_id}", row=0))
        self.add_item(PauseResumeButton(self.music_cog, self.guild_id, custom_id=f"music_cog_pause_resume_{guild_id}", row=0))
        self.add_item(SkipButton(self.music_cog, self.guild_id, custom_id=f"music_cog_skip_{guild_id}", row=0))

        # Linha 2
        self.add_item(AddButton(self.music_cog, self.guild_id, custom_id=f"music_cog_add_{guild_id}", row=1))
        self.add_item(ListQueueButton(self.music_cog, self.guild_id, custom_id=f"music_cog_list_queue_{guild_id}", row=1))
        if show_shuffle_button:
            self.add_item(ShuffleButton(self.music_cog, self.guild_id, custom_id=f"music_cog_shuffle_{guild_id}", row=1))
        self.add_item(StopButton(self.music_cog, self.guild_id, custom_id=f"music_cog_stop_{guild_id}", row=1))

        self._update_pause_resume_button_state()

    def _update_pause_resume_button_state(self):
        for item in self.children:
            if isinstance(item, PauseResumeButton):
                guild = self.music_cog.bot.get_guild(self.guild_id)
                if not guild: return
                vc = guild.voice_client

                is_currently_paused = vc and vc.is_connected() and vc.is_paused()
                playback_state = self.music_cog.playback_states.get(self.guild_id)
                if playback_state and playback_state.get('is_paused', False):
                    is_currently_paused = True

                item.label = "Retomar" if is_currently_paused else "Pausar"
                item.emoji = "▶️" if is_currently_paused else "⏸️"
                break

class PreviousButton(discord.ui.Button):
    def __init__(self, music_cog, guild_id: int, *, custom_id: str, row: int = 0):
        super().__init__(label="Anterior", emoji="⏮️", style=discord.ButtonStyle.secondary, row=row, custom_id=custom_id)
        self.music_cog = music_cog
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild:
            return await interaction.response.send_message("`Comando indisponível em DMs.`", ephemeral=True)
        if interaction.user.voice is None or interaction.guild.voice_client is None or interaction.user.voice.channel != interaction.guild.voice_client.channel:
            return await interaction.response.send_message("`Você precisa estar no mesmo canal de voz que o bot para usar este botão.`", ephemeral=True)

        now = asyncio.get_event_loop().time()
        button_custom_id_base = "music_cog_previous"

        guild_button_clicks = self.music_cog.last_click_timestamps.setdefault(interaction.guild_id, {})
        user_clicks_for_button = guild_button_clicks.setdefault(button_custom_id_base, {})
        last_click_time = user_clicks_for_button.get(interaction.user.id, 0)

        if (now - last_click_time) < self.music_cog.DEBOUNCE_SECONDS:
            await interaction.response.send_message(f"`Você está clicando rápido demais! Tente novamente em {self.music_cog.DEBOUNCE_SECONDS:.0f} segundos.`", ephemeral=True, delete_after=self.music_cog.DEBOUNCE_SECONDS)
            return

        user_clicks_for_button[interaction.user.id] = now
        await interaction.response.defer(ephemeral=False)

        history = self.music_cog.get_history(self.guild_id)
        if not history:
            sent_msg = await interaction.followup.send("`Sem histórico de músicas.`")
            self.music_cog.bot.loop.create_task(self.music_cog.delete_message_after_delay(sent_msg, self.music_cog.DELETE_DELAY))
            return

        vc = interaction.guild.voice_client
        self.music_cog.prefetched_stream_info.pop(self.guild_id, None)

        if self.guild_id in self.music_cog.playback_states:
            old_state = self.music_cog.playback_states.pop(self.guild_id, None)
            if old_state and old_state.get('task'):
                try: old_state['task'].cancel()
                except Exception: pass

        prev_song_data = history.pop()
        current_song_data = self.music_cog.current_song_info.get(self.guild_id)
        queue = self.music_cog.get_queue(self.guild_id)

        if current_song_data: queue.appendleft(current_song_data)
        queue.appendleft(prev_song_data)

        self.music_cog.playing_previous_song_flag[interaction.guild.id] = True
        if vc.is_playing() or vc.is_paused(): vc.stop()
        else: await self.music_cog.play_next_song(interaction.guild.id)

        sent_message = await interaction.followup.send("`Voltando para música anterior.`")
        self.music_cog.bot.loop.create_task(self.music_cog.delete_message_after_delay(sent_message, self.music_cog.DELETE_DELAY))

class PauseResumeButton(discord.ui.Button):
    def __init__(self, music_cog, guild_id: int, *, custom_id: str, row: int = 0):
        super().__init__(label="Pausar", emoji="⏸️", style=discord.ButtonStyle.secondary, row=row, custom_id=custom_id)
        self.music_cog = music_cog
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild:
            return await interaction.response.send_message("`Comando indisponível em DMs.`", ephemeral=True)
        if interaction.user.voice is None or interaction.guild.voice_client is None or interaction.user.voice.channel != interaction.guild.voice_client.channel:
            return await interaction.response.send_message("`Você precisa estar no mesmo canal de voz que o bot para usar este botão.`", ephemeral=True)

        vc = interaction.guild.voice_client
        if not vc: return await interaction.response.send_message("`Bot não conectado.`", ephemeral=True)

        current_song_info = self.music_cog.current_song_info.get(self.guild_id)
        if not current_song_info: return await interaction.response.send_message("`Nenhuma música carregada.`", ephemeral=True)

        await interaction.response.defer()
        action_performed = ""
        state = self.music_cog.playback_states.get(self.guild_id)

        if vc.is_paused():
            if state and state.get('is_paused', False):
                state['start_system_time'] = self.music_cog.bot.loop.time()
                state['is_paused'] = False
            vc.resume()
            self.label = "Pausar"; self.emoji = "⏸️"; action_performed = "Música retomada."
        elif vc.is_playing():
            if state and not state.get('is_paused', True):
                now_pause = self.music_cog.bot.loop.time()
                if state.get('start_system_time'):
                    state['accumulated_play_time'] += (now_pause - state['start_system_time'])
                state['is_paused'] = True
            vc.pause()
            self.label = "Retomar"; self.emoji = "▶️"; action_performed = "Música pausada."

        active_message = self.music_cog.active_player_messages.get(self.guild_id)
        if active_message and state and current_song_info:
            current_time_for_embed = state['accumulated_play_time']
            if not state['is_paused'] and state.get('start_system_time'):
                 current_time_for_embed += (self.music_cog.bot.loop.time() - state['start_system_time'])

            next_title = self.music_cog._get_next_song_title(self.guild_id)

            queue = self.music_cog.get_queue(self.guild_id)
            provider = self.music_cog.playlist_provider.get(self.guild_id)
            total_songs = len(queue)
            if provider and provider.get('tracks'):
                total_songs += len(provider.get('tracks'))
            show_shuffle = total_songs >= 5

            new_view = PlayerControlsView(self.music_cog, self.guild_id, show_shuffle_button=show_shuffle)

            new_embed = self.music_cog._create_song_embed(
                 current_song_info,
                 state['is_paused'],
                 current_progress_seconds=current_time_for_embed,
                 total_duration_seconds=state['total_duration'],
                 next_song_title=next_title
            )
            try: await active_message.edit(embed=new_embed, view=new_view)
            except discord.HTTPException as e: print(f"Erro ao editar msg no PauseResumeButton: {e}")

        if action_performed and interaction.channel:
            try:
                sent_msg = await interaction.followup.send(f"`{action_performed}`")
                self.music_cog.bot.loop.create_task(self.music_cog.delete_message_after_delay(sent_msg, self.music_cog.DELETE_DELAY))
            except discord.HTTPException as e: print(f"Falha ao enviar followup no PauseResume: {e}")

class SkipButton(discord.ui.Button):
    def __init__(self, music_cog, guild_id: int, *, custom_id: str, row: int = 0):
        super().__init__(label="Pular", emoji="⏭️", style=discord.ButtonStyle.secondary, row=row, custom_id=custom_id)
        self.music_cog = music_cog
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild:
            return await interaction.response.send_message("`Comando indisponível em DMs.`", ephemeral=True)
        if interaction.user.voice is None or interaction.guild.voice_client is None or interaction.user.voice.channel != interaction.guild.voice_client.channel:
            return await interaction.response.send_message("`Você precisa estar no mesmo canal de voz que o bot para usar este botão.`", ephemeral=True)

        now = asyncio.get_event_loop().time()
        guild_button_clicks = self.music_cog.last_click_timestamps.setdefault(interaction.guild_id, {})
        user_clicks_for_button = guild_button_clicks.setdefault("music_cog_skip", {})
        last_click_time = user_clicks_for_button.get(interaction.user.id, 0)

        if (now - last_click_time) < self.music_cog.DEBOUNCE_SECONDS:
            return await interaction.response.send_message(f"`Você está clicando rápido demais! Tente novamente em {self.music_cog.DEBOUNCE_SECONDS:.0f} segundos.`", ephemeral=True, delete_after=self.music_cog.DEBOUNCE_SECONDS)

        user_clicks_for_button[interaction.user.id] = now
        await interaction.response.defer(ephemeral=False)

        skipped = await self.music_cog._perform_skip(interaction.guild.id)
        if skipped:
            sent_message = await interaction.followup.send("`Música pulada.`")
            self.music_cog.bot.loop.create_task(self.music_cog.delete_message_after_delay(sent_message, self.music_cog.DELETE_DELAY))
        else:
            await interaction.followup.send("`Nada tocando para pular.`", ephemeral=True)

class AddButton(discord.ui.Button):
    def __init__(self, music_cog, guild_id: int, *, custom_id: str, row: int = 1):
        super().__init__(label="Adicionar", emoji="➕", style=discord.ButtonStyle.success, row=row, custom_id=custom_id)
        self.music_cog = music_cog
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild:
            return await interaction.response.send_message("`Comando indisponível em DMs.`", ephemeral=True)
        if interaction.user.voice is None or interaction.guild.voice_client is None or \
           interaction.user.voice.channel != interaction.guild.voice_client.channel:
            return await interaction.response.send_message("`Você precisa estar no mesmo canal de voz que o bot para usar este botão.`", ephemeral=True)

        now = asyncio.get_event_loop().time()
        button_custom_id_base = "music_cog_add"
        guild_button_clicks = self.music_cog.last_click_timestamps.setdefault(interaction.guild_id, {})
        user_clicks_for_button = guild_button_clicks.setdefault(button_custom_id_base, {})
        last_click_time = user_clicks_for_button.get(interaction.user.id, 0)

        if (now - last_click_time) < self.music_cog.DEBOUNCE_SECONDS:
            await interaction.response.send_message(f"`Você está clicando rápido demais! Tente novamente em {self.music_cog.DEBOUNCE_SECONDS:.0f} segundos.`", ephemeral=True, delete_after=self.music_cog.DEBOUNCE_SECONDS)
            return
        user_clicks_for_button[interaction.user.id] = now

        await interaction.response.send_message(
            "`Digite o nome ou envie o link da música/playlist (não precisa usar /). Você tem 1 minuto.`",
            ephemeral=True
        )

        def check(m):
            return m.author == interaction.user and m.channel == interaction.channel

        try:
            message = await self.music_cog.bot.wait_for('message', check=check, timeout=60.0)

            await interaction.edit_original_response(content="`Buscando sua música...`")

            try:
                await message.delete()
            except discord.HTTPException:
                pass

            query = message.content
            await self.music_cog._handle_query(interaction, query, is_button_interaction=True)

            try:
                await interaction.delete_original_response()
            except discord.HTTPException:
                pass

        except asyncio.TimeoutError:
            try:
                await interaction.edit_original_response(content="`Tempo esgotado. Tente novamente clicando no botão 'Adicionar'.`")
                await asyncio.sleep(self.music_cog.DELETE_DELAY)
                await interaction.delete_original_response()
            except discord.HTTPException:
                pass
        except Exception as e:
            try:
                await interaction.edit_original_response(content=f"`Ocorreu um erro: {e}`")
                await asyncio.sleep(self.music_cog.DELETE_DELAY)
                await interaction.delete_original_response()
            except discord.HTTPException:
                pass

class ListQueueButton(discord.ui.Button):
    def __init__(self, music_cog, guild_id: int, *, custom_id: str, row: int = 1):
        super().__init__(label="Lista", emoji="📜", style=discord.ButtonStyle.primary, row=row, custom_id=custom_id)
        self.music_cog = music_cog
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild:
            return await interaction.response.send_message("`Comando indisponível em DMs.`", ephemeral=True)

        if interaction.user.voice is None or interaction.guild.voice_client is None or \
           interaction.user.voice.channel != interaction.guild.voice_client.channel:
            return await interaction.response.send_message("`Você precisa estar no mesmo canal de voz que o bot para usar este botão.`", ephemeral=True)

        now = asyncio.get_event_loop().time()
        button_custom_id_base = "music_cog_list_queue"

        guild_button_clicks = self.music_cog.last_click_timestamps.setdefault(interaction.guild_id, {})
        user_clicks_for_button = guild_button_clicks.setdefault(button_custom_id_base, {})
        last_click_time = user_clicks_for_button.get(interaction.user.id, 0)

        if (now - last_click_time) < self.music_cog.DEBOUNCE_SECONDS:
            await interaction.response.send_message(
                f"`Você está clicando rápido demais! Tente novamente em {self.music_cog.DEBOUNCE_SECONDS:.0f} segundos.`",
                ephemeral=True,
                delete_after=self.music_cog.DEBOUNCE_SECONDS
            )
            return
        user_clicks_for_button[interaction.user.id] = now

        await self.music_cog.queue_command.callback(self.music_cog, interaction)

class StopButton(discord.ui.Button):
    def __init__(self, music_cog, guild_id: int, *, custom_id: str, row: int = 1):
        super().__init__(label="Parar", emoji="⏹️", style=discord.ButtonStyle.danger, row=row, custom_id=custom_id)
        self.music_cog = music_cog
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild:
            return await interaction.response.send_message("`Comando indisponível em DMs.`", ephemeral=True)
        if interaction.user.voice is None or interaction.guild.voice_client is None or interaction.user.voice.channel != interaction.guild.voice_client.channel:
            return await interaction.response.send_message("`Você precisa estar no mesmo canal de voz que o bot para usar este botão.`", ephemeral=True)

        now = asyncio.get_event_loop().time()
        button_custom_id_base = "music_cog_stop"
        guild_button_clicks = self.music_cog.last_click_timestamps.setdefault(interaction.guild_id, {})
        user_clicks_for_button = guild_button_clicks.setdefault(button_custom_id_base, {})
        last_click_time = user_clicks_for_button.get(interaction.user.id, 0)

        if (now - last_click_time) < self.music_cog.DEBOUNCE_SECONDS:
            await interaction.response.send_message(f"`Você está clicando rápido demais! Tente novamente em {self.music_cog.DEBOUNCE_SECONDS:.0f} segundos.`", ephemeral=True, delete_after=self.music_cog.DEBOUNCE_SECONDS)
            return
        user_clicks_for_button[interaction.user.id] = now

        await interaction.response.defer(ephemeral=False)
        notification_channel = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None

        await self.music_cog.stop_player_and_cleanup(self.guild_id, notification_channel, "Reprodução parada pelo botão.")

        sent_message = await interaction.followup.send("`Player parado e fila limpa.`")
        self.music_cog.bot.loop.create_task(self.music_cog.delete_message_after_delay(sent_message, self.music_cog.DELETE_DELAY))

class ShuffleButton(discord.ui.Button):
    def __init__(self, music_cog, guild_id: int, *, custom_id: str, row: int = 1):
        super().__init__(label="Embaralhar", emoji="🔀", style=discord.ButtonStyle.primary, row=row, custom_id=custom_id)
        self.music_cog = music_cog
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild:
            return await interaction.response.send_message("`Comando indisponível em DMs.`", ephemeral=True)
        if interaction.user.voice is None or interaction.guild.voice_client is None or \
           interaction.user.voice.channel != interaction.guild.voice_client.channel:
            return await interaction.response.send_message("`Você precisa estar no mesmo canal de voz que o bot para usar este botão.`", ephemeral=True)

        await interaction.response.defer(ephemeral=True)

        shuffled = await self.music_cog._shuffle_queue(self.guild_id)

        if shuffled:
            await interaction.followup.send("`Fila embaralhada!`", ephemeral=True)
            await self.music_cog._update_or_send_player_message(self.guild_id, self.music_cog.current_song_info.get(self.guild_id))
        else:
            await interaction.followup.send("`Não há músicas suficientes na fila para embaralhar.`", ephemeral=True)

class MusicCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.song_queues = {}
        self.current_song_info = {}
        self.active_player_messages = {}
        self.song_history = {}
        self.guild_music_channels = {}
        self.prefetched_stream_info = {}
        self.YDL_OPTS = YDL_OPTS_DEFAULT
        self.executor = ThreadPoolExecutor(max_workers=10)

        self.last_click_timestamps = {}
        self.DEBOUNCE_SECONDS = 4
        self.DELETE_DELAY = 10
        self.PLAYLIST_BUFFER_SIZE = 10
        self.playing_previous_song_flag = {}
        self.playlist_just_added = {}

        self.playback_states = {}
        self.PROGRESS_BAR_UPDATE_INTERVAL = 1
        self.PROGRESS_BAR_LENGTH = 20

        self.playlist_provider = {}
        self.provider_lock = {}

        self.base_path = os.path.dirname(os.path.abspath(__file__))
        self.INTRO_AUDIO_FILENAME_FULL = os.path.join(self.base_path, "intro.mp3")
        self.FINAL_AUDIO_FILENAME_FULL = os.path.join(self.base_path, "final.mp3")

        self.intro_played_this_connection = {}
        self.guild_intro_events = {}

        self.last_message_move_time = {}
        self.MOVE_MESSAGE_COOLDOWN = 5

        self.sp = None
        if SPOTIPY_CLIENT_ID != "SEU_SPOTIPY_CLIENT_ID" and SPOTIPY_CLIENT_SECRET != "SEU_SPOTIPY_CLIENT_SECRET":
            try:
                auth_manager = SpotifyClientCredentials(client_id=SPOTIPY_CLIENT_ID, client_secret=SPOTIPY_CLIENT_SECRET)
                self.sp = spotipy.Spotify(auth_manager=auth_manager)
                self.sp.search("test", type='track', limit=1)
                print("Conectado à API do Spotify com sucesso.")
            except Exception as e:
                print(f"Falha ao inicializar o Spotipy ou credenciais inválidas: {e}")
                self.sp = None
        else:
            print("As credenciais do Spotify não foram configuradas. O suporte ao Spotify será desativado.")

    async def delete_message_after_delay(self, message: discord.Message, delay: int):
        await asyncio.sleep(delay)
        try: await message.delete()
        except discord.HTTPException: pass

    async def delete_interaction_response_after_delay(self, interaction: discord.Interaction, delay: int):
        await asyncio.sleep(delay)
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass

    def get_queue(self, guild_id: int) -> collections.deque:
        return self.song_queues.setdefault(guild_id, collections.deque())

    def get_history(self, guild_id: int) -> collections.deque:
        return self.song_history.setdefault(guild_id, collections.deque(maxlen=10))

    async def _shuffle_queue(self, guild_id: int) -> bool:
        """Embaralha a fila de músicas, incluindo as do provedor de playlist."""
        queue = self.get_queue(guild_id)
        provider = self.playlist_provider.get(guild_id)

        provider_tracks_shuffled = False
        if provider and provider.get('tracks') and len(provider['tracks']) > 1:
            track_list = list(provider['tracks'])
            random.shuffle(track_list)
            provider['tracks'] = collections.deque(track_list)
            provider_tracks_shuffled = True

        queue_shuffled = False
        if len(queue) > 1:
            random.shuffle(queue)
            queue_shuffled = True

        if provider_tracks_shuffled or queue_shuffled:
            self.prefetched_stream_info.pop(guild_id, None)

            if not queue and provider_tracks_shuffled:
                self.bot.loop.create_task(self._prepare_next_song_for_queue(guild_id))
            else:
                self.bot.loop.create_task(self._prefetch_next_song_url(guild_id))

            current_song = self.current_song_info.get(guild_id)
            guild = self.bot.get_guild(guild_id)
            vc = guild.voice_client if guild else None
            if current_song and vc:
                await self._update_or_send_player_message(guild_id, current_song, is_paused=vc.is_paused())
            return True

        return False

    def _format_duration(self, seconds: float) -> str:
        if seconds is None or not isinstance(seconds, (int, float)) or seconds < 0:
            return "??:??"
        try:
            seconds = int(float(seconds))
        except (ValueError, TypeError):
            return "??:??"

        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        if hours > 0:
            return f"{hours:01d}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:02d}:{seconds:02d}"

    def _create_progress_bar_string(self, current_seconds: float, total_seconds: float) -> str:
        if total_seconds is None or total_seconds <= 0: return ""
        if current_seconds is None: current_seconds = 0.0

        current_seconds = max(0, float(current_seconds))
        total_seconds = float(total_seconds)

        progress_ratio = min(current_seconds / total_seconds, 1.0) if total_seconds > 0 else 0.0
        filled_length = int(self.PROGRESS_BAR_LENGTH * progress_ratio)

        bar = '█' * filled_length + '░' * (self.PROGRESS_BAR_LENGTH - filled_length)

        current_time_str = self._format_duration(current_seconds)
        total_time_str = self._format_duration(total_seconds)

        return f"`[{current_time_str} / {total_time_str}]`\n`{bar}`"

    def _get_next_song_title(self, guild_id: int) -> str:
        queue = self.get_queue(guild_id)
        if queue:
            return queue[0].get('title', 'Nenhuma')

        provider = self.playlist_provider.get(guild_id)
        if provider and provider.get('tracks'):
            raw_track = provider['tracks'][0]
            provider_type = provider.get('type')
            if provider_type == 'spotify':
                if 'artists' in raw_track:
                    return raw_track.get('name', 'Próxima da playlist')
                else:
                    return raw_track.get('title', 'Próxima da playlist')
            elif provider_type == 'youtube':
                return raw_track.get('title', 'Próxima da playlist')
            elif raw_track.get('is_prepared'):
                 return raw_track.get('title', 'Próxima da playlist')

        return 'Nenhuma'

    def _get_platform_details(self, platform_name: str):
        platform_name = str(platform_name).lower()
        if 'spotify' in platform_name:
            return "https://upload.wikimedia.org/wikipedia/commons/thumb/1/19/Spotify_logo_without_text.svg/2048px-Spotify_logo_without_text.svg.png", discord.Color.green(), "Spotify"
        elif 'youtube' in platform_name:
            return "https://upload.wikimedia.org/wikipedia/commons/thumb/0/09/YouTube_full-color_icon_%282017%29.svg/1024px-YouTube_full-color_icon_%282017%29.svg.png", discord.Color.red(), "YouTube"
        elif 'soundcloud' in platform_name:
            return "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a2/Antu_soundcloud.svg/2048px-Antu_soundcloud.svg.png", discord.Color.orange(), "SoundCloud"
        else:
            return None, discord.Color.blue(), "Música"

    def _create_song_embed(self, song_data, is_paused=False, current_progress_seconds=None, total_duration_seconds=None, next_song_title=None):
        title_text = song_data.get('title', "Título Indisponível")
        title_label = "Tocando Agora" if not is_paused else "Pausado"

        source_platform = song_data.get('source_platform', '')
        icon_url, color, platform_name = self._get_platform_details(source_platform)

        if is_paused:
            color = discord.Color.orange()

        embed = discord.Embed(
            description=f"**[{title_text}]({song_data.get('webpage_url', '#')})**",
            color=color
        )

        if icon_url:
            embed.set_author(name=title_label, icon_url=icon_url)
        else:
            embed.title = f"🎶 {title_label}"

        if song_data.get('thumbnail'):
            embed.set_thumbnail(url=song_data['thumbnail'])

        if current_progress_seconds is not None and total_duration_seconds is not None and total_duration_seconds > 0:
            progress_bar_str = self._create_progress_bar_string(current_progress_seconds, total_duration_seconds)
            embed.add_field(name="Duração", value=progress_bar_str, inline=False)

        if next_song_title and next_song_title != 'Nenhuma':
             embed.add_field(name="✨ Próxima Música", value=next_song_title[:1020] + ('...' if len(next_song_title)>1020 else ''), inline=False)

        requester_name = song_data.get('requester', 'Desconhecido')
        embed.set_footer(text=f"Pedido por: {requester_name} | by henrique")
        return embed

    async def _update_or_send_player_message(self, guild_id: int, song_data, is_paused=False):
        channel = self.guild_music_channels.get(guild_id)
        if not channel:
            guild = self.bot.get_guild(guild_id)
            if guild and guild.voice_client and guild.voice_client.channel:
                if guild.text_channels: channel = guild.text_channels[0]; self.guild_music_channels[guild_id] = channel
                else: print(f"Erro crítico: Sem canal de texto no servidor {guild_id}."); return
            else: return

        current_progress = None; total_duration = None
        next_title = self._get_next_song_title(guild_id)

        state = self.playback_states.get(guild_id)
        if state:
            current_progress = state['accumulated_play_time']
            if not state['is_paused'] and state.get('start_system_time'):
                 current_progress += (self.bot.loop.time() - state['start_system_time'])
            total_duration = state.get('total_duration')
            if total_duration: current_progress = min(current_progress, total_duration)

        if song_data:
            song_data['guild_id'] = guild_id
        else:
            return

        embed = self._create_song_embed(song_data, is_paused, current_progress, total_duration, next_title)

        queue = self.get_queue(guild_id)
        provider = self.playlist_provider.get(guild_id)
        total_songs = len(queue)
        if provider and provider.get('tracks'):
            total_songs += len(provider.get('tracks'))
        show_shuffle = total_songs >= 5

        view = PlayerControlsView(self, guild_id, show_shuffle_button=show_shuffle)

        active_message = self.active_player_messages.get(guild_id)
        if active_message:
            try: await active_message.edit(content=None, embed=embed, view=view); return
            except discord.NotFound: self.active_player_messages.pop(guild_id, None); active_message = None
            except discord.HTTPException: self.active_player_messages.pop(guild_id, None); active_message = None
            except Exception as e: print(f"Erro (edit player guild {guild_id}): {e}."); self.active_player_messages.pop(guild_id, None); active_message = None

        if not active_message and isinstance(channel, discord.TextChannel):
            try: self.active_player_messages[guild_id] = await channel.send(embed=embed, view=view)
            except Exception as e: print(f"Erro ao enviar nova msg player (guild {guild_id}): {e}")

    async def _update_progress_bar_task(self, guild_id: int, original_song_webpage_url: str):
        try:
            while True:
                await asyncio.sleep(self.PROGRESS_BAR_UPDATE_INTERVAL)
                guild = self.bot.get_guild(guild_id)
                if not guild: return

                vc = guild.voice_client
                current_song = self.current_song_info.get(guild_id)
                state = self.playback_states.get(guild_id)

                if not vc or not vc.is_connected() or \
                   not current_song or not state or \
                   current_song.get('webpage_url') != original_song_webpage_url or \
                   (not vc.is_playing() and not vc.is_paused() and not state.get('is_paused', False)):
                    return

                current_playback_time = state['accumulated_play_time']
                if not state['is_paused'] and state.get('start_system_time'):
                    current_playback_time += (self.bot.loop.time() - state['start_system_time'])

                current_playback_time = min(current_playback_time, state.get('total_duration', float('inf')))

                active_message = self.active_player_messages.get(guild_id)
                if not active_message:
                    await asyncio.sleep(0.5)
                    continue

                next_title = self._get_next_song_title(guild_id)

                current_song['guild_id'] = guild_id

                queue = self.get_queue(guild_id)
                provider = self.playlist_provider.get(guild_id)
                total_songs = len(queue)
                if provider and provider.get('tracks'):
                    total_songs += len(provider.get('tracks'))
                show_shuffle = total_songs >= 5

                view = PlayerControlsView(self, guild_id, show_shuffle_button=show_shuffle)

                new_embed = self._create_song_embed(
                    current_song,
                    is_paused=state['is_paused'],
                    current_progress_seconds=current_playback_time,
                    total_duration_seconds=state['total_duration'],
                    next_song_title=next_title
                )

                try:
                    await active_message.edit(embed=new_embed, view=view)
                except discord.NotFound:
                    self.active_player_messages.pop(guild_id, None)
                    continue
                except discord.HTTPException as e_edit:
                    if e_edit.status == 429:
                        await asyncio.sleep(getattr(e_edit, 'retry_after', self.PROGRESS_BAR_UPDATE_INTERVAL))
                    else: return
                except Exception as e_unexp:
                    print(f"[PROGRESS_TASK] Erro inesperado ao editar progresso: {e_unexp}"); return
        except asyncio.CancelledError: pass
        except Exception as e: print(f"[PROGRESS_TASK] Erro na task de progresso para {guild_id}: {e}")
        finally:
            current_state_for_cleanup = self.playback_states.get(guild_id)
            if current_state_for_cleanup and current_state_for_cleanup.get('task') is asyncio.current_task():
                self.playback_states.pop(guild_id, None)

    def _blocking_extract_info(self, query_or_url, process_for_stream_url=False, process_playlist=False):
        opts = self.YDL_OPTS.copy()
        is_url = "http" in str(query_or_url).lower()

        if is_url:
            opts.pop('default_search', None)
            if process_playlist:
                opts['noplaylist'] = False
                opts['extract_flat'] = 'in_playlist'
            else:
                opts['noplaylist'] = True
        else:
            opts['default_search'] = 'ytsearch1:'
            opts['noplaylist'] = True

        if process_for_stream_url:
            opts.pop('extract_flat', None)

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(query_or_url, download=False)
            return info
        except yt_dlp.utils.DownloadError as e:
            if "Sign in to confirm your age" in str(e):
                raise AgeRestrictionError(original_query=query_or_url, underlying_exception=e)
            raise

    async def _prefetch_next_song_url(self, guild_id: int):
        queue = self.get_queue(guild_id)
        if not queue: self.prefetched_stream_info.pop(guild_id, None); return

        next_song_data = queue[0]
        current_prefetch = self.prefetched_stream_info.get(guild_id)

        if current_prefetch and \
           current_prefetch.get('webpage_url') == next_song_data.get('webpage_url') and \
           current_prefetch.get('stream_url'):
            return

        target_url = next_song_data.get('webpage_url')
        if not target_url:
             self.prefetched_stream_info.pop(guild_id, None)
             print(f"[PREFETCH_WARN][{guild_id}] Tentativa de pré-carregar música sem webpage_url: {next_song_data.get('title')}")
             return

        self.prefetched_stream_info[guild_id] = {'webpage_url': target_url, 'stream_url': None, 'title': 'Pré-carregando...'}
        try:
            info = await self.bot.loop.run_in_executor(
                self.executor,
                functools.partial(self._blocking_extract_info, target_url, process_for_stream_url=True)
            )
            actual_info = info.get('entries', [info])[0] if info and info.get('entries') else info

            if actual_info and 'url' in actual_info:
                current_queue_after_prefetch = self.get_queue(guild_id)
                if current_queue_after_prefetch and current_queue_after_prefetch[0].get('webpage_url') == target_url:
                    self.prefetched_stream_info[guild_id] = {
                        'webpage_url': target_url,
                        'stream_url': actual_info['url'],
                        'title': actual_info.get('title', target_url),
                        'thumbnail': actual_info.get('thumbnail'),
                        'duration': actual_info.get('duration')
                    }
                else:
                    self.prefetched_stream_info.pop(guild_id, None)
            else:
                self.prefetched_stream_info.pop(guild_id, None)
        except Exception as e:
            print(f"[{guild_id}] Erro ao pré-carregar '{next_song_data.get('title', 'Desconhecida')}': {e}")
            if self.prefetched_stream_info.get(guild_id, {}).get('webpage_url') == target_url:
                self.prefetched_stream_info.pop(guild_id, None)

    async def _play_intro_audio(self, guild_id: int, vc: discord.VoiceClient):
        existing_intro_event = self.guild_intro_events.pop(guild_id, None)
        if isinstance(existing_intro_event, asyncio.Event) and not existing_intro_event.is_set():
            self.bot.loop.call_soon_threadsafe(existing_intro_event.set)

        if self.intro_played_this_connection.get(guild_id, False):
            return

        if not os.path.exists(self.INTRO_AUDIO_FILENAME_FULL):
            return

        if not (vc and vc.is_connected()) or vc.is_playing():
            return

        intro_finished_event = asyncio.Event()
        self.guild_intro_events[guild_id] = intro_finished_event

        source_ref = {'value': None}
        try:
            self.intro_played_this_connection[guild_id] = True
            source = discord.FFmpegPCMAudio(self.INTRO_AUDIO_FILENAME_FULL, **FFMPEG_OPTS_LOCAL)
            source_ref['value'] = source

            def after_intro_playback(error):
                if error:
                    print(f"[{guild_id}] Erro durante playback da introdução: {error}")

                if not intro_finished_event.is_set():
                    self.bot.loop.call_soon_threadsafe(intro_finished_event.set)

                if self.guild_intro_events.get(guild_id) is intro_finished_event:
                    self.guild_intro_events.pop(guild_id, None)
                source_ref['value'] = None

            vc.play(source, after=after_intro_playback)
            await asyncio.wait_for(intro_finished_event.wait(), timeout=60.0)

        except asyncio.TimeoutError:
            print(f"[{guild_id}] Timeout (60s) aguardando a introdução.")
            self.intro_played_this_connection[guild_id] = True
            if vc and vc.is_playing() and vc.source == source_ref['value'] and source_ref['value'] is not None:
                vc.stop()
            if not intro_finished_event.is_set():
                self.bot.loop.call_soon_threadsafe(intro_finished_event.set)
        except Exception as e_play:
            print(f"[{guild_id}] Exceção durante _play_intro_audio: {e_play}")
            self.intro_played_this_connection[guild_id] = False
            if not intro_finished_event.is_set():
                self.bot.loop.call_soon_threadsafe(intro_finished_event.set)
        finally:
            if self.guild_intro_events.get(guild_id) is intro_finished_event:
                self.guild_intro_events.pop(guild_id, None)
            if not intro_finished_event.is_set():
                self.bot.loop.call_soon_threadsafe(intro_finished_event.set)

    async def play_next_song(self, guild_id: int):
        if guild_id in self.playback_states:
            old_state = self.playback_states.pop(guild_id, None)
            if old_state and old_state.get('task') and not old_state['task'].done():
                try: old_state['task'].cancel()
                except Exception: pass

        guild = self.bot.get_guild(guild_id)
        if not guild: return await self.cleanup_player_state(guild_id, "Erro: servidor não encontrado.")

        vc = guild.voice_client
        notification_channel = self.guild_music_channels.get(guild_id)
        if not vc or not vc.is_connected(): return await self.cleanup_player_state(guild_id, "Bot desconectado.")

        is_playing_previous = self.playing_previous_song_flag.pop(guild_id, False)
        if not is_playing_previous and self.current_song_info.get(guild_id):
            self.get_history(guild_id).append(self.current_song_info[guild_id])

        song_to_play = None
        queue = self.get_queue(guild_id)
        provider = self.playlist_provider.get(guild_id)

        if queue:
            song_to_play = queue.popleft().copy()
        elif provider and provider.get('tracks'):
            try:
                song_to_play = await self._prepare_song_from_provider(guild_id)
            except Exception as e:
                if notification_channel:
                    await notification_channel.send(f"`Erro ao processar música da playlist, pulando. Erro: {e}`", delete_after=15)
                return await self.song_finished_handler(guild_id, e)

        if not song_to_play:
            self.current_song_info.pop(guild_id, None); self.prefetched_stream_info.pop(guild_id, None)
            player_msg = self.active_player_messages.get(guild_id)
            if player_msg:
                try: await player_msg.edit(content="`⏹️ Fila finalizada! Nenhuma música na fila.`", embed=None, view=None)
                except Exception: self.active_player_messages.pop(guild_id, None)
            await self._cleanup_provider(guild_id)
            self.playlist_just_added[guild_id] = False
            self.bot.loop.create_task(self._auto_disconnect_task(guild_id, 60)); return

        self.current_song_info[guild_id] = song_to_play
        stream_url = None

        target_url_for_stream = song_to_play.get('webpage_url')
        if not target_url_for_stream:
            if notification_channel:
                try: await notification_channel.send(f"`Erro: Música '{song_to_play.get('title')}' sem URL para tocar. Pulando.`", delete_after=self.DELETE_DELAY)
                except discord.HTTPException: pass
            return await self.song_finished_handler(guild_id, "Música sem webpage_url")

        prefetched = self.prefetched_stream_info.get(guild_id)
        if prefetched and prefetched.get('webpage_url') == target_url_for_stream and prefetched.get('stream_url'):
            stream_url = prefetched['stream_url']
            song_to_play.update({k: v for k, v in prefetched.items() if k != 'stream_url'})
            self.current_song_info[guild_id] = song_to_play
            self.prefetched_stream_info.pop(guild_id, None)
        else:
            try:
                info_extraction = await self.bot.loop.run_in_executor(
                    self.executor,
                    functools.partial(self._blocking_extract_info, target_url_for_stream, process_for_stream_url=True)
                )
                actual_info = info_extraction.get('entries', [info_extraction])[0] if info_extraction and info_extraction.get('entries') else info_extraction

                if actual_info and 'url' in actual_info:
                    stream_url = actual_info['url']
                    song_to_play['title'] = actual_info.get('title', song_to_play['title'])
                    song_to_play['thumbnail'] = actual_info.get('thumbnail', song_to_play.get('thumbnail'))
                    song_to_play['duration'] = actual_info.get('duration')
                    self.current_song_info[guild_id] = song_to_play
                else:
                    raise yt_dlp.utils.DownloadError("URL de stream não encontrado na extração para tocar.")
            except AgeRestrictionError as are:
                if notification_channel:
                    try: await notification_channel.send(f"`'{song_to_play.get('title', are.original_query)}' tem restrição de idade e não foi possível tocar.`", delete_after=self.DELETE_DELAY)
                    except discord.HTTPException: pass
                return await self.song_finished_handler(guild_id, are)
            except Exception as e:
                if notification_channel:
                    try: await notification_channel.send(f"`Erro ao obter stream para '{song_to_play.get('title', '')}': {e}`", delete_after=self.DELETE_DELAY)
                    except discord.HTTPException: pass
                return await self.song_finished_handler(guild_id, e)

        if not stream_url:
            if notification_channel:
                try: await notification_channel.send(f"`Não foi possível obter URL de stream para '{song_to_play.get('title', '')}'. Pulando.`", delete_after=self.DELETE_DELAY)
                except discord.HTTPException: pass
            return await self.song_finished_handler(guild_id, "URL de stream final não encontrado")

        try:
            source = discord.FFmpegPCMAudio(stream_url, **FFMPEG_OPTS)
            vc.play(source, after=lambda e: self.bot.loop.create_task(self.song_finished_handler(guild_id, e)))

            total_duration_seconds = song_to_play.get('duration')
            valid_duration = False
            if total_duration_seconds is not None:
                try:
                    total_duration_seconds = float(total_duration_seconds)
                    if total_duration_seconds > 0: valid_duration = True
                except (ValueError, TypeError): valid_duration = False

            if valid_duration:
                self.playback_states[guild_id] = {
                    'start_system_time': self.bot.loop.time(), 'accumulated_play_time': 0.0,
                    'total_duration': total_duration_seconds, 'task': None, 'is_paused': False
                }
            else: self.playback_states.pop(guild_id, None)

            await self._update_or_send_player_message(guild_id, song_to_play, vc.is_paused())

            if valid_duration and guild_id in self.playback_states:
                self.playback_states[guild_id]['task'] = self.bot.loop.create_task(
                    self._update_progress_bar_task(guild_id, song_to_play.get('webpage_url'))
                )

            if self.get_queue(guild_id):
                self.bot.loop.create_task(self._prefetch_next_song_url(guild_id))
            elif self.playlist_provider.get(guild_id) and self.playlist_provider.get(guild_id).get('tracks'):
                self.bot.loop.create_task(self._prepare_next_song_for_queue(guild_id))

        except Exception as e:
            print(f"[{guild_id}] Erro durante vc.play() para '{song_to_play.get('title', '')}': {e}")
            if notification_channel:
                try: await notification_channel.send(f"`Erro ao tocar '{song_to_play.get('title', '')}': {e}`", delete_after=self.DELETE_DELAY)
                except discord.HTTPException: pass
            await self.song_finished_handler(guild_id, e)

    async def song_finished_handler(self, guild_id: int, error=None):
        if error: print(f"Música finalizada (guild {guild_id}) com erro: {error}")
        await self.play_next_song(guild_id)

    async def _auto_disconnect_task(self, guild_id: int, delay: int):
        await asyncio.sleep(delay)
        guild = self.bot.get_guild(guild_id); vc = guild.voice_client if guild else None

        intro_event_active = False
        intro_event = self.guild_intro_events.get(guild_id)
        if isinstance(intro_event, asyncio.Event) and not intro_event.is_set():
            intro_event_active = True

        is_provider_active = guild_id in self.playlist_provider

        if vc and vc.is_connected() and \
           not self.get_queue(guild_id) and \
           not (vc.is_playing() or vc.is_paused()) and \
           not is_provider_active and \
           not intro_event_active:

            notification_channel = self.guild_music_channels.get(guild_id)
            can_play_final_audio = os.path.exists(self.FINAL_AUDIO_FILENAME_FULL)

            async def disconnect_and_cleanup_actions():
                await self.stop_player_and_cleanup(guild_id, notification_channel, "Desconectado automaticamente por inatividade.")
                if vc and vc.is_connected():
                    await vc.disconnect()

                for state_dict in [
                    self.guild_music_channels, self.song_queues, self.current_song_info,
                    self.song_history, self.prefetched_stream_info, self.playback_states,
                    self.active_player_messages, self.last_click_timestamps,
                    self.playing_previous_song_flag, self.intro_played_this_connection,
                    self.guild_intro_events, self.last_message_move_time,
                    self.playlist_provider, self.provider_lock, self.playlist_just_added
                ]:
                    if guild_id in state_dict:
                        item = state_dict.pop(guild_id, None)
                        if isinstance(item, asyncio.Event) and not item.is_set():
                            self.bot.loop.call_soon_threadsafe(item.set)
                print(f"[{guild_id}] Estado da guild completamente limpo por inatividade.")


            if can_play_final_audio and vc and vc.is_connected() and not vc.is_playing():
                try:
                    final_audio_event = asyncio.Event()
                    def after_final_audio(error):
                        if error: print(f"[{guild_id}] Erro ao tocar final.mp3: {error}")
                        self.bot.loop.call_soon_threadsafe(final_audio_event.set)

                    source = discord.FFmpegPCMAudio(self.FINAL_AUDIO_FILENAME_FULL, **FFMPEG_OPTS_LOCAL)
                    vc.play(source, after=after_final_audio)
                    await final_audio_event.wait()
                    await disconnect_and_cleanup_actions()
                except Exception as e:
                    print(f"[{guild_id}] Exceção ao tentar tocar final.mp3: {e}")
                    await disconnect_and_cleanup_actions()
            else:
                 await disconnect_and_cleanup_actions()

    async def cleanup_player_state(self, guild_id: int, cleanup_message_content: str = None):
        if guild_id in self.playback_states:
            state = self.playback_states.pop(guild_id, None)
            if state and state.get('task') and not state['task'].done():
                try: state['task'].cancel()
                except Exception: pass

        self.current_song_info.pop(guild_id, None); self.get_queue(guild_id).clear(); self.prefetched_stream_info.pop(guild_id, None)
        self.playlist_just_added[guild_id] = False
        player_msg = self.active_player_messages.pop(guild_id, None)
        delete_player_msg_after_delay = cleanup_message_content in [
            "Desconectado automaticamente por inatividade.", "Reprodução parada pelo botão.",
            "O bot foi desconectado do canal de voz.", "Desconectado por comando."
        ]
        if player_msg:
            try:
                if cleanup_message_content:
                    await player_msg.edit(content=f'`{cleanup_message_content}`', embed=None, view=None)
                    if delete_player_msg_after_delay:
                        self.bot.loop.create_task(self.delete_message_after_delay(player_msg, self.DELETE_DELAY))
                else:
                    await player_msg.delete()
            except discord.HTTPException: pass
        elif cleanup_message_content and not delete_player_msg_after_delay :
            channel = self.guild_music_channels.get(guild_id)
            if channel:
                try: temp_msg = await channel.send(f'`{cleanup_message_content}`'); self.bot.loop.create_task(self.delete_message_after_delay(temp_msg, self.DELETE_DELAY))
                except discord.HTTPException: pass

    async def _cleanup_provider(self, guild_id: int):
        if guild_id in self.playlist_provider:
            self.playlist_provider.pop(guild_id, None)
            self.provider_lock.pop(guild_id, None)
            self.playlist_just_added[guild_id] = False
            print(f"[{guild_id}] Provedor de playlist limpo.")

    async def stop_player_and_cleanup(self, guild_id: int, channel_for_message: discord.TextChannel = None, stop_reason: str = "Reprodução parada."):
        guild = self.bot.get_guild(guild_id); vc = guild.voice_client if guild else None
        if vc and (vc.is_playing() or vc.is_paused()): vc.stop()

        intro_event = self.guild_intro_events.pop(guild_id, None)
        if isinstance(intro_event, asyncio.Event) and not intro_event.is_set():
            self.bot.loop.call_soon_threadsafe(intro_event.set)

        await self._cleanup_provider(guild_id)
        await self.cleanup_player_state(guild_id, stop_reason)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.id == self.bot.user.id and before.channel and not after.channel:
            guild_id = before.channel.guild.id
            
            await asyncio.sleep(1.5)
            
            guild = self.bot.get_guild(guild_id)
            if not guild: return
            
            vc_after_delay = guild.voice_client
            
            if vc_after_delay and vc_after_delay.is_connected():
                print(f"[{guild_id}] Movimento de canal detectado para {vc_after_delay.channel.name}. Limpeza ignorada.")
                return

            print(f"[{guild_id}] Bot desconectado do canal {before.channel.name}. Limpando estado.")
            notification_channel = self.guild_music_channels.get(guild_id)

            await self._cleanup_provider(guild_id)
            await self.stop_player_and_cleanup(guild_id, notification_channel, "O bot foi desconectado do canal de voz.")

            for state_dict in [
                self.guild_music_channels, self.song_queues, self.current_song_info,
                self.song_history, self.prefetched_stream_info, self.playback_states,
                self.active_player_messages, self.last_click_timestamps,
                self.playing_previous_song_flag, self.intro_played_this_connection,
                self.guild_intro_events, self.last_message_move_time,
                self.playlist_provider, self.provider_lock, self.playlist_just_added
            ]:
                if guild_id in state_dict:
                    item = state_dict.pop(guild_id, None)
                    if isinstance(item, asyncio.Event) and not item.is_set():
                        self.bot.loop.call_soon_threadsafe(item.set)
            print(f"[{guild_id}] Estado da guild completamente limpo em on_voice_state_update.")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return

        guild_id = message.guild.id
        player_message = self.active_player_messages.get(guild_id)

        if not player_message or message.channel.id != player_message.channel.id:
            return

        vc = message.guild.voice_client
        if not vc or not (vc.is_playing() or vc.is_paused()):
            return

        now = self.bot.loop.time()
        last_move = self.last_message_move_time.get(guild_id, 0)
        if (now - last_move) < self.MOVE_MESSAGE_COOLDOWN:
            return

        self.last_message_move_time[guild_id] = now

        try:
            current_song = self.current_song_info.get(guild_id)
            if not current_song:
                return

            await player_message.delete()
            self.active_player_messages.pop(guild_id, None)
            await self._update_or_send_player_message(guild_id, current_song, vc.is_paused())

        except discord.NotFound:
            self.active_player_messages.pop(guild_id, None)
        except Exception as e:
            print(f"Erro ao mover mensagem do player: {e}")

    def _spotify_to_yt_search_query(self, track_info):
        artists = [artist['name'] for artist in track_info['artists']]
        return f"{track_info['name']} - {', '.join(artists)}"

    def _prepare_song_data(self, entry, requester_name, source_platform, fallback_title="Título Desconhecido", provider_source=None):
        if not entry:
            return None

        title = entry.get('title')
        if not title:
            is_fallback_url = "http" in str(fallback_title).lower()
            title = "Título Desconhecido" if is_fallback_url else fallback_title

        webpage_url = entry.get('webpage_url') or entry.get('url')

        return {
            'webpage_url': webpage_url,
            'title': title,
            'requester': requester_name,
            'thumbnail': entry.get('thumbnail'),
            'duration': entry.get('duration'),
            'source_platform': source_platform,
            'provider_source': provider_source
        }

    async def _handle_spotify_track(self, track_id, user):
        if not self.sp:
            raise Exception("O suporte ao Spotify não está configurado.")

        track_info = self.sp.track(track_id)
        search_query = self._spotify_to_yt_search_query(track_info)
        yt_info = await self.bot.loop.run_in_executor(self.executor, functools.partial(self._blocking_extract_info, search_query))

        if not yt_info or not yt_info.get('entries'):
            raise Exception(f"Não foi possível encontrar '{track_info.get('name')}' no YouTube.")

        yt_entry = yt_info['entries'][0]

        if not yt_entry.get('thumbnail') and track_info.get('album', {}).get('images'):
            yt_entry['thumbnail'] = track_info['album']['images'][0]['url']

        return [self._prepare_song_data(yt_entry, user.display_name, 'spotify', fallback_title=track_info.get('name'))], None

    async def _prepare_song_from_provider(self, guild_id: int):
        provider = self.playlist_provider.get(guild_id)
        if not provider or not provider.get('tracks'):
            await self._cleanup_provider(guild_id)
            return None

        lock = self.provider_lock.get(guild_id)
        if not lock: return None

        async with lock:
            if not provider.get('tracks'):
                await self._cleanup_provider(guild_id)
                return None

            raw_track = provider['tracks'].popleft()

            if raw_track.get('is_prepared'):
                raw_track.pop('is_prepared', None)
                return raw_track

            requester = provider['requester']
            provider_type = provider['type']

            if provider_type == 'spotify' and len(provider['tracks']) < 5 and provider.get('next_url'):
                self.bot.loop.create_task(self._continue_spotify_playlist_load(guild_id))

        prepared_song = None
        if provider_type == 'spotify':
            if 'artists' not in raw_track and raw_track.get('id'):
                try:
                    raw_track = await self.bot.loop.run_in_executor(self.executor, lambda: self.sp.track(raw_track['id']))
                except Exception as e:
                    print(f"Falha ao buscar detalhes da faixa do Spotify: {e}")
                    return None

            search_query = self._spotify_to_yt_search_query(raw_track)
            yt_info = await self.bot.loop.run_in_executor(self.executor, functools.partial(self._blocking_extract_info, search_query))
            if yt_info and yt_info.get('entries'):
                entry = yt_info['entries'][0]
                if not entry.get('thumbnail') and raw_track.get('album', {}).get('images'):
                     entry['thumbnail'] = raw_track['album']['images'][0]['url']
                prepared_song = self._prepare_song_data(
                    entry, requester.display_name, 'spotify',
                    fallback_title=raw_track.get('name'), provider_source=provider.get('provider_source')
                )
        elif provider_type == 'youtube':
            prepared_song = self._prepare_song_data(
                raw_track, requester.display_name, 'youtube',
                fallback_title=raw_track.get('title'), provider_source='youtube'
            )

        if not prepared_song:
            raise Exception(f"Falha ao preparar a música '{raw_track.get('name', 'desconhecida')}' da playlist.")

        return prepared_song

    async def _prepare_next_song_for_queue(self, guild_id: int):
        try:
            provider = self.playlist_provider.get(guild_id)
            if not provider or not provider.get('tracks'):
                return

            prepared_song = await self._prepare_song_from_provider(guild_id)
            if prepared_song:
                self.get_queue(guild_id).append(prepared_song)
                print(f"[{guild_id}] Pré-carregou '{prepared_song['title']}' na fila.")
        except Exception as e:
            print(f"[{guild_id}] Erro ao pré-carregar próxima música da playlist: {e}")

    async def _continue_spotify_playlist_load(self, guild_id: int):
        provider = self.playlist_provider.get(guild_id)
        if not provider or provider['type'] != 'spotify': return

        lock = self.provider_lock.get(guild_id)
        if not lock: return

        while True:
            async with lock:
                provider = self.playlist_provider.get(guild_id)
                if not provider or not provider.get('next_url'):
                    break

                try:
                    next_page_data = await self.bot.loop.run_in_executor(
                        self.executor,
                        functools.partial(self.sp.next, provider['last_page_data'])
                    )
                    if not next_page_data:
                        provider['next_url'] = None
                        break

                    if provider.get('provider_source') == 'playlist':
                        new_tracks = [item['track'] for item in next_page_data['items'] if item.get('track') and item['track'].get('name')]
                    else:
                        new_tracks = next_page_data['items']
                        album_artists = provider.get('album_artists', [])
                        for track in new_tracks:
                            track['artists'] = album_artists

                    provider['tracks'].extend(new_tracks)
                    provider['next_url'] = next_page_data.get('next')
                    provider['last_page_data'] = next_page_data

                    print(f"[{guild_id}] Carregou nova página do Spotify. Total de faixas no provedor: {len(provider['tracks'])}")

                except Exception as e:
                    print(f"[{guild_id}] Erro ao carregar próxima página do Spotify: {e}")
                    if guild_id in self.playlist_provider:
                        self.playlist_provider[guild_id]['next_url'] = None
                    break

            await asyncio.sleep(2)

    async def _setup_spotify_playlist_provider(self, playlist_id, user, interaction):
        if not self.sp: raise Exception("O suporte ao Spotify não está configurado.")

        try:
            playlist_info = self.sp.playlist(playlist_id, fields="name,tracks.total,images")
            playlist_title = playlist_info.get('name', 'Playlist do Spotify')
            total_tracks = playlist_info.get('tracks', {}).get('total', 0)
            thumbnail_url = playlist_info['images'][0]['url'] if playlist_info.get('images') else None

            tracks_data = self.sp.playlist_items(playlist_id, limit=50)
            tracks = [item['track'] for item in tracks_data['items'] if item.get('track') and item['track'].get('name')]
        except Exception as e: raise Exception(f"Falha ao buscar a playlist do Spotify: {e}")

        if not tracks: raise Exception("A playlist do Spotify está vazia ou não foi encontrada.")

        guild_id = interaction.guild.id
        if self.playlist_provider.get(guild_id):
            lock = self.provider_lock.get(guild_id)
            async with lock:
                self.playlist_provider[guild_id]['tracks'].extend(tracks)
        else:
            self.playlist_provider[guild_id] = {
                'tracks': collections.deque(tracks), 'requester': user, 'playlist_title': playlist_title,
                'type': 'spotify', 'provider_source': 'playlist', 'next_url': tracks_data.get('next'),
                'last_page_data': tracks_data, 'thumbnail': thumbnail_url
            }
            self.provider_lock.setdefault(guild_id, asyncio.Lock())
            self.playlist_just_added[guild_id] = True
            print(f"[{guild_id}] Novo provedor de playlist Spotify criado com {len(tracks)} músicas iniciais.")

        return total_tracks, playlist_title, thumbnail_url

    async def _setup_spotify_album_provider(self, album_id, user, interaction):
        if not self.sp: raise Exception("O suporte ao Spotify não está configurado.")

        try:
            album_info = self.sp.album(album_id)
            album_title = album_info.get('name', 'Álbum do Spotify')
            thumbnail_url = album_info['images'][0]['url'] if album_info.get('images') else None
            tracks_data = self.sp.album_tracks(album_id, limit=50)
            tracks = tracks_data['items']
        except Exception as e: raise Exception(f"Falha ao buscar o álbum do Spotify: {e}")

        if not tracks: raise Exception("O álbum do Spotify está vazio ou não foi encontrado.")

        album_artists = album_info.get('artists', [])
        for track in tracks:
            track['artists'] = album_artists

        guild_id = interaction.guild.id
        if self.playlist_provider.get(guild_id):
            lock = self.provider_lock.get(guild_id)
            async with lock:
                self.playlist_provider[guild_id]['tracks'].extend(tracks)
        else:
            self.playlist_provider[guild_id] = {
                'tracks': collections.deque(tracks), 'requester': user, 'playlist_title': album_title,
                'type': 'spotify', 'provider_source': 'album', 'next_url': tracks_data.get('next'),
                'last_page_data': tracks_data, 'album_artists': album_artists, 'thumbnail': thumbnail_url
            }
            self.provider_lock.setdefault(guild_id, asyncio.Lock())
            self.playlist_just_added[guild_id] = True
            print(f"[{guild_id}] Novo provedor de álbum Spotify criado com {len(tracks)} músicas.")

        return len(tracks), album_title, thumbnail_url

    async def _setup_youtube_playlist_provider(self, url, user, interaction):
        info = await self.bot.loop.run_in_executor(
            self.executor, functools.partial(self._blocking_extract_info, url, process_playlist=True)
        )
        if not info or not info.get('entries'):
            raise Exception("Não foi possível processar a playlist/mix do YouTube.")

        playlist_title = info.get('title', "Playlist/Mix do YouTube")
        tracks = info['entries']
        thumbnail_url = info.get('thumbnail') or (tracks[0].get('thumbnail') if tracks else None)

        guild_id = interaction.guild.id
        if self.playlist_provider.get(guild_id):
            lock = self.provider_lock.get(guild_id)
            async with lock:
                self.playlist_provider[guild_id]['tracks'].extend(tracks)
        else:
            self.playlist_provider[guild_id] = {
                'tracks': collections.deque(tracks), 'requester': user,
                'playlist_title': playlist_title, 'type': 'youtube', 'thumbnail': thumbnail_url
            }
            self.provider_lock.setdefault(guild_id, asyncio.Lock())
            self.playlist_just_added[guild_id] = True
            print(f"[{guild_id}] Novo provedor de playlist/mix YouTube criado.")

        return len(tracks), playlist_title, thumbnail_url

    async def _handle_search_or_url(self, query, user):
        info = await self.bot.loop.run_in_executor(self.executor, functools.partial(self._blocking_extract_info, query))
        if not info:
            raise Exception(f"Não consegui encontrar nada para: '{query}'")

        entry = info.get('entries', [info])[0]
        source_platform = entry.get('extractor_key', 'youtube').lower()
        prepared_song = self._prepare_song_data(entry, user.display_name, source_platform, fallback_title=query)
        return [prepared_song] if prepared_song else [], None

    async def _setup_spotify_recommendation_provider(self, user, interaction, artist_id=None, query=None):
        if not self.sp:
            raise Exception("O suporte ao Spotify não está configurado.")

        seed_artists = []
        artist_name = "sua busca"
        thumbnail_url = None

        if artist_id:
            try:
                artist_info = self.sp.artist(artist_id)
                seed_artists.append(artist_info['id'])
                artist_name = artist_info['name']
                if artist_info.get('images'):
                    thumbnail_url = artist_info['images'][0]['url']
            except Exception as e:
                raise Exception(f"Não foi possível encontrar o artista com o ID fornecido.")

        elif query:
            match = re.search(r"(Mix de|Rádio de|This is)\s+([^\s]+)", query, re.IGNORECASE)
            if match:
                search_term = match.group(2)
            else:
                search_term = query.split('/')[-1].split('?')[0].replace('-', ' ')

            try:
                results = self.sp.search(q=f'artist:{search_term}', type='artist', limit=1)
                if not results['artists']['items']:
                    raise Exception(f"Não encontrei um artista para '{search_term}'.")
                artist_info = results['artists']['items'][0]
                seed_artists.append(artist_info['id'])
                artist_name = artist_info['name']
                if artist_info.get('images'):
                    thumbnail_url = artist_info['images'][0]['url']
            except Exception as e:
                raise Exception(f"Falha ao buscar recomendações: {e}")

        if not seed_artists:
            raise Exception("Não foi possível encontrar um artista para gerar a rádio.")

        try:
            recs = self.sp.recommendations(seed_artists=seed_artists, limit=50)
            tracks = recs['tracks']
        except Exception as e:
            raise Exception(f"Não foi possível obter recomendações do Spotify: {e}")

        if not tracks:
            raise Exception("Não foram encontradas recomendações para este artista.")

        guild_id = interaction.guild.id
        self.playlist_provider[guild_id] = {
            'tracks': collections.deque(tracks),
            'requester': user,
            'playlist_title': f"Rádio de {artist_name}",
            'type': 'spotify',
            'provider_source': 'recommendations',
            'next_url': None,
            'last_page_data': None,
            'thumbnail': thumbnail_url
        }
        self.provider_lock.setdefault(guild_id, asyncio.Lock())
        self.playlist_just_added[guild_id] = True
        print(f"[{guild_id}] Novo provedor de Recomendações/Rádio criado para o artista '{artist_name}'.")

        return len(tracks), artist_name, thumbnail_url

    async def _handle_query(self, interaction: discord.Interaction, query: str, is_button_interaction: bool = False):
        if "intl-pt" in query:
            query = query.replace("intl-pt/", "")

        user = interaction.user
        guild_id = interaction.guild.id

        if not user.voice or not user.voice.channel:
            msg_content = "`Você precisa estar em um canal de voz para adicionar músicas!`"
            if is_button_interaction: await interaction.channel.send(msg_content, delete_after=self.DELETE_DELAY)
            else:
                await interaction.edit_original_response(content=msg_content)
                self.bot.loop.create_task(self.delete_interaction_response_after_delay(interaction, self.DELETE_DELAY))
            return

        vc = interaction.guild.voice_client
        if not vc or not vc.is_connected():
            vc = await user.voice.channel.connect()
            self.intro_played_this_connection[guild_id] = False
        elif vc.channel != user.voice.channel:
            await vc.move_to(user.voice.channel)
            self.intro_played_this_connection[guild_id] = False

        is_starting_playback = not (vc.is_playing() or vc.is_paused()) and not self.get_queue(guild_id) and not self.playlist_provider.get(guild_id)

        try:
            is_spotify_url = "spotify.com" in query.lower()
            youtube_playlist_match = re.search(r"(&list=|\/playlist\?list=)", query)
            final_embed = None
            songs_to_add = []

            if is_spotify_url:
                spotify_match = re.search(r"open\.spotify\.com/(intl-pt/)?(track|playlist|album|artist)/([a-zA-Z0-9]+)", query)

                if spotify_match:
                    spotify_type = spotify_match.group(2)
                    spotify_id = spotify_match.group(3)

                    if spotify_type == 'track':
                        songs_to_add, _ = await self._handle_spotify_track(spotify_id, user)
                    elif spotify_type == 'playlist':
                        count, title, thumb = await self._setup_spotify_playlist_provider(spotify_id, user, interaction)
                        icon_url, color, _ = self._get_platform_details('spotify')
                        final_embed = discord.Embed(title=f"Playlist Adicionada", description=f"**'{title}'** com {count} músicas.", color=color)
                        if thumb: final_embed.set_thumbnail(url=thumb)

                    elif spotify_type == 'album':
                        count, title, thumb = await self._setup_spotify_album_provider(spotify_id, user, interaction)
                        icon_url, color, _ = self._get_platform_details('spotify')
                        final_embed = discord.Embed(title=f"Álbum Adicionado", description=f"**'{title}'** com {count} músicas.", color=color)
                        if thumb: final_embed.set_thumbnail(url=thumb)

                    elif spotify_type == 'artist':
                        count, title, thumb = await self._setup_spotify_recommendation_provider(artist_id=spotify_id, user=user, interaction=interaction)
                        icon_url, color, _ = self._get_platform_details('spotify')
                        final_embed = discord.Embed(title=f"Rádio Iniciada", description=f"Baseada em **'{title}'** com {count} músicas.", color=color)
                        if thumb: final_embed.set_thumbnail(url=thumb)
                    else:
                        raise Exception("Este tipo de link do Spotify não é suportado diretamente.")
                else:
                    count, title, thumb = await self._setup_spotify_recommendation_provider(query=query, user=user, interaction=interaction)
                    icon_url, color, _ = self._get_platform_details('spotify')
                    final_embed = discord.Embed(title=f"Estação de Rádio Iniciada", description=f"Baseada em **'{title}'** com {count} músicas.", color=color)
                    if thumb: final_embed.set_thumbnail(url=thumb)

            elif youtube_playlist_match:
                count, title, thumb = await self._setup_youtube_playlist_provider(query, user, interaction)
                icon_url, color, _ = self._get_platform_details('youtube')
                final_embed = discord.Embed(title=f"Playlist Adicionada", description=f"**'{title}'** com {count} músicas.", color=color)
                if thumb: final_embed.set_thumbnail(url=thumb)
            else:
                songs_to_add, _ = await self._handle_search_or_url(query, user)

            if songs_to_add:
                song_data = songs_to_add[0]
                self.get_queue(guild_id).extend(songs_to_add)
                icon_url, color, _ = self._get_platform_details(song_data.get('source_platform'))
                final_embed = discord.Embed(title="Adicionado à Fila", description=f"**{song_data.get('title', 'Música desconhecida')}**", color=color)
                if song_data.get('thumbnail'):
                    final_embed.set_thumbnail(url=song_data.get('thumbnail'))

            if not final_embed:
                raise Exception("Não foi possível processar sua solicitação.")
            
            final_embed.set_footer(text=f"Pedido por: {user.display_name}")

            if is_button_interaction:
                await interaction.channel.send(embed=final_embed, delete_after=self.DELETE_DELAY)
            else:
                await interaction.edit_original_response(content=None, embed=final_embed)
                self.bot.loop.create_task(self.delete_interaction_response_after_delay(interaction, self.DELETE_DELAY))

            if is_starting_playback:
                await self._play_intro_audio(interaction.guild.id, vc)
                await self.play_next_song(interaction.guild.id)

        except Exception as e:
            error_message = f"`Ocorreu um erro: {e}`"
            if is_button_interaction:
                 await interaction.channel.send(error_message, delete_after=self.DELETE_DELAY)
            else:
                try:
                    if not interaction.response.is_done():
                        await interaction.edit_original_response(content=error_message, embed=None)
                        self.bot.loop.create_task(self.delete_interaction_response_after_delay(interaction, self.DELETE_DELAY))
                    else:
                        msg = await interaction.followup.send(error_message)
                        self.bot.loop.create_task(self.delete_message_after_delay(msg, 10))
                except discord.HTTPException:
                    pass

    @app_commands.command(name="join", description="Faz o bot entrar no seu canal de voz.")
    async def join_command(self, interaction: discord.Interaction):
        if not interaction.user.voice or not interaction.user.voice.channel:
            return await interaction.response.send_message("`Você não está em um canal de voz!`", ephemeral=True)
        user_vc_channel = interaction.user.voice.channel
        if isinstance(interaction.channel, discord.TextChannel): self.guild_music_channels[interaction.guild.id] = interaction.channel
        else: return await interaction.response.send_message("`Comando deve ser usado em um canal de texto.`", ephemeral=True)

        vc = interaction.guild.voice_client
        moved_or_newly_connected = False

        try:
            if vc and vc.is_connected():
                if vc.channel != user_vc_channel:
                    await vc.move_to(user_vc_channel)
                    self.intro_played_this_connection[interaction.guild.id] = False
                    moved_or_newly_connected = True
                    await interaction.response.send_message(f"`Movido para: {user_vc_channel.name}`", delete_after=self.DELETE_DELAY)
                else:
                    await interaction.response.send_message("`Já estou neste canal.`", delete_after=self.DELETE_DELAY)
            else:
                vc = await user_vc_channel.connect()
                self.intro_played_this_connection[interaction.guild.id] = False
                moved_or_newly_connected = True
                await interaction.response.send_message(f"`Conectado a: {user_vc_channel.name}`", delete_after=self.DELETE_DELAY)
        except Exception as e:
            print(f"[{interaction.guild.id}] Erro no join: {e}")
            await interaction.response.send_message(f"`Erro ao entrar no canal: {e}`", ephemeral=True)
            return

        vc = interaction.guild.voice_client
        if moved_or_newly_connected and vc and vc.is_connected() and \
           not vc.is_playing() and not vc.is_paused() and \
           not self.get_queue(interaction.guild.id) and \
           not self.current_song_info.get(interaction.guild.id):
            await self._play_intro_audio(interaction.guild.id, vc)

    @app_commands.command(name="leave", description="Faz o bot sair do canal de voz e limpar a fila.")
    async def leave_command(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client
        notification_channel = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else self.guild_music_channels.get(interaction.guild.id)
        if vc and vc.is_connected():
            await self.stop_player_and_cleanup(interaction.guild.id, notification_channel, "Desconectado por comando.")
            await vc.disconnect()
            await interaction.response.send_message("`Desconectado do canal de voz.`", delete_after=self.DELETE_DELAY)
        else:
            await interaction.response.send_message("`Não estou conectado a um canal de voz.`", ephemeral=True)

    @app_commands.command(name="play", description="Toca uma música ou adiciona à fila.")
    @app_commands.describe(query="Nome/URL da música (YouTube/Spotify/SoundCloud) ou URL de playlist (YouTube/Spotify).")
    async def play_command(self, interaction: discord.Interaction, query: str):
        if not isinstance(interaction.channel, discord.TextChannel):
            return await interaction.response.send_message("`Use este comando em um canal de texto.`", ephemeral=True)
        self.guild_music_channels[interaction.guild.id] = interaction.channel

        await interaction.response.defer(ephemeral=False, thinking=True)
        await self._handle_query(interaction, query)

    async def _perform_skip(self, guild_id: int) -> bool:
        guild = self.bot.get_guild(guild_id)
        if not guild: return False
        vc = guild.voice_client

        if vc and (vc.is_playing() or vc.is_paused()):
            if guild_id in self.playback_states:
                state = self.playback_states.pop(guild_id, None)
                if state and state.get('task'):
                    try: state['task'].cancel()
                    except Exception: pass
            self.prefetched_stream_info.pop(guild_id, None)
            vc.stop()
            return True
        return False

    @app_commands.command(name="skip", description="Pula a música atual.")
    async def skip_command(self, interaction: discord.Interaction):
        if not (interaction.user.voice and interaction.guild.voice_client and interaction.user.voice.channel == interaction.guild.voice_client.channel):
            return await interaction.response.send_message("`Você precisa estar no mesmo canal de voz que o bot.`", ephemeral=True)

        await interaction.response.defer(ephemeral=False)

        skipped = await self._perform_skip(interaction.guild.id)
        if skipped:
            sent_message = await interaction.followup.send("`Música pulada.`")
            self.bot.loop.create_task(self.delete_message_after_delay(sent_message, self.DELETE_DELAY))
        else:
            await interaction.followup.send("`Nada tocando para pular.`", ephemeral=True)

    @app_commands.command(name="stop", description="Para a música e limpa a fila.")
    async def stop_command(self, interaction: discord.Interaction):
        if not (interaction.user.voice and interaction.guild.voice_client and interaction.user.voice.channel == interaction.guild.voice_client.channel):
            return await interaction.response.send_message("`Você precisa estar no mesmo canal de voz que o bot.`", ephemeral=True)

        await interaction.response.defer(ephemeral=False)
        notification_channel = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else self.guild_music_channels.get(interaction.guild.id)
        await self.stop_player_and_cleanup(interaction.guild.id, notification_channel, "Reprodução parada por comando.")
        await interaction.followup.send("`Player parado e fila limpa.`", delete_after=self.DELETE_DELAY)

    @app_commands.command(name="pause", description="Pausa a música atual.")
    async def pause_command(self, interaction: discord.Interaction):
        if not (interaction.user.voice and interaction.guild.voice_client and interaction.user.voice.channel == interaction.guild.voice_client.channel):
            return await interaction.response.send_message("`Você precisa estar no mesmo canal de voz que o bot.`", ephemeral=True)

        vc = interaction.guild.voice_client
        await interaction.response.defer()

        if vc and vc.is_playing():
            state = self.playback_states.get(interaction.guild.id)
            if state and not state.get('is_paused', True):
                now = self.bot.loop.time()
                if state.get('start_system_time'):
                    state['accumulated_play_time'] += (now - state['start_system_time'])
                state['is_paused'] = True
            vc.pause()

            current_song = self.current_song_info.get(interaction.guild.id)
            player_message = self.active_player_messages.get(interaction.guild.id)
            if current_song and player_message and isinstance(player_message.view, PlayerControlsView) and state:
                player_message.view._update_pause_resume_button_state()
                try:
                    next_title = self._get_next_song_title(interaction.guild.id)

                    current_song['guild_id'] = interaction.guild.id

                    queue = self.get_queue(interaction.guild.id)
                    provider = self.playlist_provider.get(interaction.guild.id)
                    total_songs = len(queue)
                    if provider and provider.get('tracks'):
                        total_songs += len(provider.get('tracks'))
                    show_shuffle = total_songs >= 5

                    new_view = PlayerControlsView(self, interaction.guild.id, show_shuffle_button=show_shuffle)

                    new_embed = self._create_song_embed(current_song, is_paused=True,
                                                        current_progress_seconds=state['accumulated_play_time'],
                                                        total_duration_seconds=state['total_duration'],
                                                        next_song_title=next_title)
                    await player_message.edit(view=new_view, embed=new_embed)
                except discord.HTTPException: pass
            await interaction.followup.send("`Música pausada.`", delete_after=self.DELETE_DELAY)
        else: await interaction.followup.send("`Nada tocando ou música já pausada.`", ephemeral=True)

    @app_commands.command(name="resume", description="Retoma a música pausada.")
    async def resume_command(self, interaction: discord.Interaction):
        if not (interaction.user.voice and interaction.guild.voice_client and interaction.user.voice.channel == interaction.guild.voice_client.channel):
            return await interaction.response.send_message("`Você precisa estar no mesmo canal de voz que o bot.`", ephemeral=True)

        vc = interaction.guild.voice_client
        await interaction.response.defer()

        if vc and vc.is_paused():
            state = self.playback_states.get(interaction.guild.id)
            if state and state.get('is_paused', False):
                state['start_system_time'] = self.bot.loop.time()
                state['is_paused'] = False
            vc.resume()

            current_song = self.current_song_info.get(interaction.guild.id)
            player_message = self.active_player_messages.get(interaction.guild.id)
            if current_song and player_message and isinstance(player_message.view, PlayerControlsView) and state:
                player_message.view._update_pause_resume_button_state()
                try:
                    next_title = self._get_next_song_title(interaction.guild.id)

                    current_song['guild_id'] = interaction.guild.id

                    queue = self.get_queue(interaction.guild.id)
                    provider = self.playlist_provider.get(interaction.guild.id)
                    total_songs = len(queue)
                    if provider and provider.get('tracks'):
                        total_songs += len(provider.get('tracks'))
                    show_shuffle = total_songs >= 5

                    new_view = PlayerControlsView(self, interaction.guild.id, show_shuffle_button=show_shuffle)

                    new_embed = self._create_song_embed(current_song, is_paused=False,
                                                        current_progress_seconds=state['accumulated_play_time'],
                                                        total_duration_seconds=state['total_duration'],
                                                        next_song_title=next_title)
                    await player_message.edit(view=new_view, embed=new_embed)
                except discord.HTTPException: pass
            await interaction.followup.send("`Música retomada.`", delete_after=self.DELETE_DELAY)
        else: await interaction.followup.send("`Nenhuma música pausada para retomar.`", ephemeral=True)

    @app_commands.command(name="queue", description="Mostra a fila de músicas atual.")
    async def queue_command(self, interaction: discord.Interaction):
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        guild_id = interaction.guild.id
        embed = discord.Embed(title="🎵 Fila de Músicas", color=discord.Color.gold())
        current_song_playing = self.current_song_info.get(guild_id)
        playback_state = self.playback_states.get(guild_id)

        if current_song_playing:
            is_paused_status = playback_state.get('is_paused', False) if playback_state else False
            current_progress = None
            total_duration = playback_state.get('total_duration') if playback_state else None

            if playback_state and total_duration:
                current_progress = playback_state.get('accumulated_play_time', 0.0)
                if not is_paused_status and playback_state.get('start_system_time'):
                    current_progress += (self.bot.loop.time() - playback_state['start_system_time'])
                current_progress = min(current_progress, total_duration)

            status = " (Pausado)" if is_paused_status else ""
            requester_name = current_song_playing.get('requester','N/A')
            duration_str = ""
            if current_progress is not None and total_duration is not None:
                duration_str = f" `[{self._format_duration(current_progress)}/{self._format_duration(total_duration)}]`"

            embed.add_field(name=f"💿 Tocando Agora{status}",
                            value=f"[{current_song_playing.get('title','Título Desconhecido')}]({current_song_playing.get('webpage_url','#')}){duration_str}\n(Por: {requester_name})",
                            inline=False)
        else:
            embed.add_field(name="💿 Tocando Agora", value="Nenhuma música tocando.", inline=False)

        q_list_display_limit = 10
        q_list_strings = []

        prepared_songs = list(self.get_queue(guild_id))
        for s_data in prepared_songs:
            if len(q_list_strings) >= q_list_display_limit: break

            requester_name_q = s_data.get('requester', 'N/A')
            song_duration_q = s_data.get('duration')
            duration_q_str = f" `({self._format_duration(song_duration_q)})`" if song_duration_q is not None else ""
            title_display_q = s_data.get('title', 'Título Desconhecido')
            title_display_q = title_display_q[:70] + ('...' if len(title_display_q) > 70 else '')
            q_list_strings.append(f"`{len(q_list_strings) + 1}.` {title_display_q}{duration_q_str} (Por: {requester_name_q})")

        provider = self.playlist_provider.get(guild_id)
        if provider and provider.get('tracks') and len(q_list_strings) < q_list_display_limit:
            provider_requester_obj = provider.get('requester')
            requester_name_raw = provider_requester_obj.display_name if provider_requester_obj else "N/A"

            remaining_slots = q_list_display_limit - len(q_list_strings)
            raw_tracks_to_show = list(provider['tracks'])[:remaining_slots]

            for raw_track in raw_tracks_to_show:
                title_display_raw, duration_raw_str = "Título Desconhecido", ""

                if raw_track.get('is_prepared'):
                    title_display_raw = raw_track.get('title', 'Título Desconhecido')
                    if (duration_s := raw_track.get('duration')):
                         duration_raw_str = f" `({self._format_duration(duration_s)})`"
                    requester_name_raw = raw_track.get('requester', 'N/A')
                elif provider['type'] == 'spotify':
                    if 'artists' in raw_track:
                        title_display_raw = raw_track.get('name', 'Título Desconhecido')
                        if (duration_ms := raw_track.get('duration_ms')):
                            duration_raw_str = f" `({self._format_duration(duration_ms / 1000)})`"
                    else:
                        title_display_raw = raw_track.get('name', 'Título Desconhecido')

                elif provider['type'] == 'youtube':
                    title_display_raw = raw_track.get('title', 'Título Desconhecido')
                    if (duration_s := raw_track.get('duration')):
                        duration_raw_str = f" `({self._format_duration(duration_s)})`"

                title_display_raw = title_display_raw[:70] + ('...' if len(title_display_raw) > 70 else '')
                q_list_strings.append(f"`{len(q_list_strings) + 1}.` {title_display_raw}{duration_raw_str} (Por: {requester_name_raw})")

        if not q_list_strings:
             embed.description = "A fila está vazia."
        else:
            embed.add_field(name="⏳ Próximas na Fila", value="\n".join(q_list_strings), inline=False)

        total_songs_in_line = len(prepared_songs)
        if provider and provider.get('tracks'):
            total_songs_in_line += len(provider.get('tracks'))

        if total_songs_in_line > len(q_list_strings):
             embed.set_footer(text=f"... e mais {total_songs_in_line - len(q_list_strings)} música(s). | by henrique")
        elif (current_song_playing or q_list_strings) and (not embed.footer or not embed.footer.text):
            embed.set_footer(text=f"{self.bot.user.name if self.bot.user else 'Bot'} - Bot de Música | by henrique")

        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="clearqueue", description="Limpa todas as músicas da fila.")
    async def clear_queue_command(self, interaction: discord.Interaction):
        if not (interaction.user.voice and interaction.guild.voice_client and interaction.user.voice.channel == interaction.guild.voice_client.channel):
            return await interaction.response.send_message("`Você precisa estar no mesmo canal de voz que o bot.`", ephemeral=True)

        queue_data = self.get_queue(interaction.guild.id)
        provider = self.playlist_provider.get(interaction.guild.id)

        if not queue_data and not provider:
            await interaction.response.send_message("`A fila já está vazia.`", ephemeral=True, delete_after=self.DELETE_DELAY)
        else:
            queue_data.clear()
            await self._cleanup_provider(interaction.guild.id)
            self.prefetched_stream_info.pop(interaction.guild.id, None)
            await interaction.response.send_message("`✅ Fila de músicas e playlists ativas foram limpas!`", delete_after=self.DELETE_DELAY)

    @commands.Cog.listener()
    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, commands.CommandNotFound): return
        print(f"Erro de comando de prefixo: {error} no comando {ctx.command}")
        try:
            if hasattr(ctx, 'send'):
                 error_msg = await ctx.send(f"`Ocorreu um erro com um comando de prefixo: {error}`")
                 await asyncio.sleep(self.DELETE_DELAY)
                 await error_msg.delete()
        except discord.HTTPException: pass
        except Exception as e: print(f"Erro adicional no on_command_error: {e}")

# --- Configuração do Bot ---
intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True
intents.members = True

bot = commands.Bot(command_prefix=SLASH_COMMAND_PREFIX, intents=intents, help_command=None)
tree = bot.tree

@bot.event
async def on_ready():
    print(f'Bot {bot.user.name} (ID: {bot.user.id}) online!')
    activity = discord.Activity(name=f"{SLASH_COMMAND_PREFIX}play", type=discord.ActivityType.listening)
    await bot.change_presence(activity=activity)
    try:
        synced = await tree.sync()
        print(f"Sincronizados {len(synced)} comandos de barra.")
    except Exception as e:
        print(f"Falha ao sincronizar comandos de barra: {e}")

@tree.command(name="help", description="Mostra a lista de comandos disponíveis.")
async def help_command_global(interaction: discord.Interaction):
    embed = discord.Embed(title="🎶 Ajuda - Comandos do Bot de Música 🎶", color=discord.Color.green())
    embed.description = (
        f"Use os comandos de barra (`{SLASH_COMMAND_PREFIX}`) para interagir com o bot.\n"
        "Controles interativos (botões) aparecerão com a música."
    )
    command_list = {
        "play <query>": "Toca uma música ou adiciona à fila. Busca no YouTube, Spotify ou SoundCloud.",
        "skip": "Pula a música atual.",
        "stop": "Para a música e limpa a fila.",
        "pause": "Pausa a música atual.",
        "resume": "Retoma a música pausada.",
        "queue": "Mostra a fila de músicas atual.",
        "clearqueue": "Limpa todas as músicas da fila.",
        "join": "Faz o bot entrar no seu canal de voz.",
        "leave": "Faz o bot sair do canal de voz e limpar a fila."
    }
    for name, value in command_list.items():
        embed.add_field(name=f"`{SLASH_COMMAND_PREFIX}{name}`", value=value, inline=False)
    embed.set_footer(text=f"{bot.user.name if bot.user else 'Bot'} - Bot de Música | by henrique")
    await interaction.response.send_message(embed=embed, ephemeral=True)

@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    error_message_content = f"`Ocorreu um erro com o comando: {str(error)[:1000]}`"
    original_error = getattr(error, 'original', error)

    if isinstance(error, app_commands.CommandNotFound): return
    elif isinstance(error, (app_commands.CheckFailure, app_commands.MissingRole, app_commands.MissingPermissions)):
        error_message_content = "`Você não tem permissão para usar este comando ou uma verificação falhou.`"
    elif isinstance(error, app_commands.CommandOnCooldown):
        error_message_content = f"`Comando em cooldown. Tente novamente em {error.retry_after:.1f} segundos.`"

    print(f"Erro no comando de barra '{interaction.command.name if interaction.command else 'desconhecido'}': {original_error or error}")

    try:
        if interaction.response.is_done(): await interaction.followup.send(error_message_content, ephemeral=True)
        else: await interaction.response.send_message(error_message_content, ephemeral=True)
    except discord.HTTPException as e_send: print(f"Falha ao enviar mensagem de erro da app_command: {e_send}")

async def main():
    async with bot:
        await bot.add_cog(MusicCog(bot))
        if TOKEN == "SEU_TOKEN_AQUI" or not TOKEN:
            print("ERRO CRÍTICO: O token do Discord não foi configurado corretamente no arquivo bot.py.")
            print("Por favor, adicione seu token e reinicie o bot.")
            return
        try:
            await bot.start(TOKEN)
        except discord.errors.LoginFailure:
            print("Falha no login: Token inválido. Verifique seu token.")
        except Exception as e:
            print(f"Erro crítico ao iniciar o bot: {e}")

if __name__ == "__main__":
    if sys.platform == "win32" and sys.version_info >= (3,8):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Bot desligado manualmente.")
    except Exception as e:
        print(f"Erro fatal durante a execução: {e}")