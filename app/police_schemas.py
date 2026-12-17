
from datetime import date, datetime
from typing import Literal, Optional
from pydantic import BaseModel, Field, ConfigDict, field_validator


class MillimeAmounts(BaseModel):
    """The amounts of a quittance are kept to the millime (3 decimals): a typed or computed 111.75059999 is saved 111.751."""

    @field_validator("*", mode="after")
    @classmethod
    def _to_millimes(cls, value):
        return round(value, 3) if isinstance(value, float) else value


class PoliceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    num_police: Optional[str] = None

    code_compagnie: Optional[int] = None
    code_client: str = Field(min_length=1, max_length=8)
    code_branche: str = Field(pattern=r"^[0-9A-Z]{1,4}$")  # as many characters as the company's Nbr_Chiffre_Code

    effet: Optional[datetime] = None
    heure_effet: Optional[datetime] = None
    expiration: Optional[datetime] = None
    echeance: Optional[str] = None

    duree: Optional[int] = None
    # the unit of the durée, as the legacy software (TPolice.Unite): A années, M mois, J jours
    unite: Optional[str] = Field(default=None, pattern=r"^[AMJ]$")
    etat: Optional[str] = None
    date_mvt: Optional[datetime] = None
    date_creation: Optional[datetime] = None

    renouvelable: Optional[bool] = None
    participation: Optional[bool] = None
    tous_risque: Optional[bool] = None
    hors_taxe: Optional[bool] = None
    flotte: Optional[bool] = None  # fleet contract: its vehicles are entered in "Véhicules de la flotte"
    terme: Optional[bool] = None  # « Terme » oui / non of Gestion des polices (dbo."TPoliceTerme", TPolice has no column)

    risque: Optional[str] = None
    num_imat: Optional[str] = None
    marque: Optional[str] = None
    serie: Optional[str] = None
    puissance: Optional[int] = None
    circulation: Optional[datetime] = None

    garantie: Optional[str] = None
    franchise: Optional[int] = None
    capital: Optional[float] = None
    neuf: Optional[float] = None
    venale: Optional[float] = None
    obser: Optional[str] = None


class QuittanceCreate(MillimeAmounts):
    model_config = ConfigDict(extra="forbid")

    date_saisie: Optional[datetime] = None
    date_emission: Optional[datetime] = None
    echeance: Optional[datetime] = None
    periode: Optional[str] = None

    prime_net: Optional[float] = None
    prime_total: Optional[float] = None
    commission: Optional[float] = None

    montant_quittance: Optional[float] = None
    solde_quittance: Optional[float] = None

    taxe: Optional[float] = None
    timbre: Optional[float] = None
    cout_attestation: Optional[float] = None
    transport: Optional[float] = None
    frais_quit: Optional[float] = None

    num_attestation: Optional[str] = None
    observation: str = ""
    type_quittance: Optional[str] = None
    # typed on the form; automatic when empty
    num_quittance: Optional[str] = Field(default=None, max_length=15)
    tne: bool = False
    re: bool = False
    avenant: bool = False


class GarantiesCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vol: Optional[float] = None
    incendie: Optional[float] = None
    bdg: Optional[float] = None
    personnes_transportees: Optional[float] = None
    ind_conducteur: Optional[float] = None
    remarquage: Optional[float] = None


class CarteVerteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    du: Optional[date] = None
    au: Optional[date] = None
    # the popup "Carte verte": the period used and what is left until the échéance (as typed, e.g. "45 jours"), remarks
    periode_consommee: Optional[str] = Field(default=None, max_length=50)
    solde_echeance: Optional[str] = Field(default=None, max_length=50)
    observations: Optional[str] = Field(default=None, max_length=200)


class RevalorisationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date_revalorisation: Optional[date] = None
    date_envoi: Optional[date] = None


# The garanties ticked under Tous risques / Dommages cumulés, each with its montant (None: ticked without one).
DommagesGarantie = Literal["collision", "acc_conducteur", "securite_passager", "incendie_emeutes", "force_nature", "autre"]


class PoliceWithQuittanceCreate(BaseModel):
    police: PoliceCreate
    quittance: Optional[QuittanceCreate] = None  # none for a police flotte: each vehicle has its own quittance
    garanties: Optional[GarantiesCreate] = None
    carte_verte: Optional[CarteVerteCreate] = None
    revalorisation: Optional[RevalorisationCreate] = None
    dommages_cumules: Optional[dict[DommagesGarantie, Optional[float]]] = None
