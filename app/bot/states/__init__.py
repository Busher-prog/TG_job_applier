"""FSM states. Persisted in Redis so progress survives restarts."""

from aiogram.fsm.state import State, StatesGroup


class UploadStates(StatesGroup):
    waiting_file = State()


class ProfileEditStates(StatesGroup):
    waiting_value = State()


class SettingsStates(StatesGroup):
    waiting_other_cv_language = State()


class BuilderStates(StatesGroup):
    answering = State()


class PreviewStates(StatesGroup):
    editing = State()


class OptimizerStates(StatesGroup):
    answering = State()


class CoverLetterStates(StatesGroup):
    waiting_vacancy = State()
    editing = State()


class JobSearchStates(StatesGroup):
    waiting_query = State()


class SearchSettingsStates(StatesGroup):
    waiting_value = State()
