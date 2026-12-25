# MieleLogic til Home Assistant

Custom integration til MieleLogic-vaskerier (Danmark og Norge). Den taler
direkte med MieleLogic, så der er ingen proxy imellem, der kan gå ned.

## Hvad du får

**Pr. maskine**
- Status: ledig, kører, reserveret, i brug, lukket eller ude af drift. Status
  kommer fra MieleLogics farvekode, og teksten bruges kun til detaljer.
- Resttid i minutter. Tallet læses fra begge tekstfelter, fordi MieleLogic
  skifter mellem formaterne "Time left / 28 min" og "Resttid: 30 min.".
- Færdig-tidspunkt. Det er glattet ud, så det ikke hopper frem og tilbage,
  når maskinens skøn ændrer sig med et minut.
- "Kører" og "Min vask" som binary sensors.

**For vaskeriet**
- *Min vask færdig*: hvornår din egen vask eller tørring er færdig.
- *Min vask kører* (binary sensor).
- *Næste ledige {type}*: første ledige tid pr. maskintype på mindst 70
  minutter. Attributten `windows` indeholder de to første.
- *Lange ledige vinduer*: alle ledige vinduer på mindst 72 minutter (1,2 t)
  inden for 48 timer. Det er dem, du kan få besked om.
- *Mine reservationer*, *Næste reservation* og en kalender med dine
  reservationer.

**Når MieleLogic er nede**
- *Forbindelse til MieleLogic* (binary sensor, diagnostik) er slukket, når
  MieleLogic ikke svarer eller svarer uden rigtige data. Attributterne viser,
  hvor gamle de seneste rigtige data er, og den sidste fejl.
- Er maskinstatus ældre end 15 minutter, bliver maskinernes enheder
  utilgængelige. Det samme sker for *Næste ledige*, *Lange ledige vinduer* og
  reservationerne, når køreplanen er for gammel. En gammel "Ledig" bliver
  altså aldrig vist, mens MieleLogic har problemer.
- Vagthunden finder ikke tider på gamle data.

**Vagthund (akut vasketid)**
- Kontakten *Vagthund: find ledig tid*. Når du tænder den, kigger integrationen
  efter en ledig tid på mindst 1,2 time inden for de næste 48 timer. Den tjekker
  hvert 2. minut om dagen og hvert 10. minut om natten.
- Findes der allerede en ledig tid, når du tænder den, får du besked med det
  samme. Ellers får du besked, så snart en tid bliver ledig.
- Den slukker selv, når den har fundet en tid, eller efter 48 timer. Den
  overlever en genstart af HA.
- Blueprintet `watchdog.yaml` sender beskeden med en Book-knap.

**Hændelser**
- `mielelogic_free_window` kommer, når et nyt ledigt vindue dukker op, fx
  fordi nogen har aflyst. Et vindue, der bare er blevet længere, tæller ikke
  som nyt, og du får ikke en byge af beskeder efter en genstart.
- `mielelogic_laundry_soon` kommer én gang for hvert helt minut (`minutes_left`),
  fra der er 30 minutter tilbage af en af dine kørsler.
- `mielelogic_laundry_finished` kommer, når en af dine kørsler er færdig.
- `mielelogic_watchdog_found` og `mielelogic_watchdog_expired` kommer fra
  vagthunden: den første, når den har fundet en tid, den anden, når den har
  givet op efter 48 timer.

**Services**
- `mielelogic.book` med `machine` eller `machine_type` og `start`. Bookingen
  venter på MieleLogics kvittering, før den melder, at den er gået igennem.
- `mielelogic.cancel` med `machine` og `start`.
- `mielelogic.refresh`.

## Hvordan "min vask" bliver fundet

MieleLogic oplyser ikke, hvem der bruger en maskine. Integrationen holder
derfor selv øje med hver kørsel. Når en maskine går fra ikke-kørende til
kørende, gemmes tidspunktet, og kørslen regnes som din, hvis du har betalt
for netop den maskine inden for 10 minutter af det tidspunkt. Kørslen er din,
indtil maskinen stopper, også hvis programmet varer mere end 90 minutter.
En ældre betaling på samme maskine tæller ikke, så naboens vask bliver ikke
taget for din. Kører en maskine allerede, når HA starter, godtages en
betaling fra de seneste 3 timer.

## Hvor ofte den henter

- Hvert 5. minut som standard. Det kan ændres i indstillingerne.
- Hvert minut, så længe en af dine egne maskiner kører.
- Hvert 15. minut om natten, kl. 00-06.
- Tidsplan og reservationer hentes højst hvert ca. 4½ minut.
- Dine betalinger hentes kun, mens en kørsel endnu ikke er knyttet til nogen.
- Ved fejl venter den længere og længere imellem forsøgene. Hvis MieleLogic
  svarer "for mange forespørgsler", holder den pause i 15 minutter.

Login-tokenet genbruges og fornyes, før det udløber (MieleLogic giver 15
minutter). Får den 401, henter den et nyt token og prøver én gang til. Afvises
adgangskoden, beder HA dig selv om at logge ind igen.

## Installation

1. HACS → ⋮ → Custom repositories → tilføj dette repo som "Integration".
2. Installér *MieleLogic* og genstart Home Assistant.
3. **Fra version 1 (proxy-udgaven):** slet den gamle "Mielelogic"-integration
   under Enheder og tjenester, før du tilføjer den nye. Den gamle opsætning
   indeholder kun proxy-adressen, så den kan ikke overføres. Slet også den
   gamle automation `mielelogic_laundry_notifications`.
4. Enheder og tjenester → Tilføj integration → *MieleLogic*. Log ind med din
   MieleLogic-konto og vælg land.

## Indstillinger

Enheder og tjenester → MieleLogic → *Konfigurer* (tandhjulet). Værdierne her er
standarden, når du ikke har ændret noget.

- **Beskeder:** hvem der får besked om færdig vask, kommende vasketid, vagthundens
  fund og nye ledige tider, og hvor mange minutter før. Vælg mellem husstandens
  brugere (alle deres telefoner), enkelte telefoner og andre enheder, der kan
  modtage beskeder. Vagthunden kan også sende til den, der tændte den. Ingen er
  valgt som standard. Slå egne automationer fra, der sender det samme.
- **Ledige tider:** hvor lang en tid skal være for at tælle som *Næste ledige*
  (70 min) og som langt ledigt vindue (72 min), og hvor langt frem de lange
  vinduer vises (48 timer).
- **Vagthund:** hvor langt frem den leder (48 timer), og hvornår den giver op
  (48 timer).
- **Vaskeriets computer:** om statussiden læses (fra), og vaskeriets åbningstid
  (kl. 7-21).
- **Opdatering:** hvor ofte MieleLogic bliver spurgt (5 min).

Vil du selv bestemme teksterne eller gøre noget andet end at sende en besked, kan
du i stedet bruge blueprints nedenfor.

## Resttid på en booket maskine

MieleLogic viser kun "Reserveret indtil ...", mens en maskine er booket, også
når den vasker. Computeren i vaskeriet kender stadig resttiden. Under
*MieleLogic → Konfigurer* kan du slå til, at den læses derfra. Det er slået fra
som standard. Integrationen bruger kontoens eget login-link og læser kun
statussiden, cirka hvert 5. minut og hvert minut, mens du vasker.
Uden for åbningstiden læses den kun, hvis du vasker. Siden viser også de maskiner,
MieleLogic udelader; de får deres egne sensorer med status og resttid. Hverken
linket eller kortnumre gemmes. Af andres vaske bruges kun maskinens status og
tid, og at vasken ikke er din. Spørg gerne vaskeriets ejer, før du slår det til.

Når sluttiden er kendt, tæller Home Assistant selv ned. "Snart færdig" kommer
derfor til tiden, også hvis MieleLogic eller siden er nede imens. Kan siden slet
ikke læses under en booket vask, kommer der ingen besked; fejlen står på
*Forbindelse til MieleLogic* som `status_page_error`.

Siden er afprøvet på ét vaskeri. Virker den ikke hos dig, så hent diagnostikken
(se *Fejlsøgning*), og opret et issue med linjerne `error`, `headings` og
`unknown_models` under `status_page`. De har kun fejlen, sidens overskrifter og ukendte
maskinmodeller. Resten af filen viser dine tider, så del ikke hele filen offentligt.

## Forskellige vaskerier

- Vaskerier uden booking får maskinstatus og beskeder om egen vask. Kalender og
  ledige tider er tomme.
- Flere i husstanden kan tilføje hver sin konto på samme vaskeri. Services skal så
  have `config_entry_id`, og blueprintenes Book-knapper virker ikke; brug
  beskederne under *Konfigurer* i stedet.

## Blueprints

Integrationen lægger selv sine blueprints i
`config/blueprints/automation/mielelogic/`, når HA starter. Når du opdaterer
via HACS og genstarter, bliver de også opdateret, og automationerne genindlæses.
Andre filer i mappen bliver ikke rørt, men ændrer du selv i en af integrationens filer,
bliver dine ændringer overskrevet ved næste opdatering.

Alle blueprints kan sende til flere telefoner på én gang.

- **laundry_done.yaml**: giver besked X minutter før din vask er færdig og
  igen, når den er færdig. Den sidste besked erstatter den første.
- **reservation_reminder.yaml**: giver besked X minutter (standard 15) før
  jeres næste reservation starter.
- **free_window.yaml**: giver besked om nye ledige vinduer, med filter på
  maskintype og klokkeslæt. Beskeden har knapperne **Annuller** og **Book**.
- **watchdog.yaml**: giver besked, når vagthunden finder en tid. Beskeden går
  kun til telefonerne hos den bruger, der tændte vagthunden, og har knapperne
  **Annuller** og **Book**.

## Fejlsøgning

Enheder og tjenester → MieleLogic → ⋮ → *Download diagnostik*. Filen viser
de rå maskinstatusser, hvem der regnes som ejer, og de beregnede vinduer.
Brugernavn og adgangskode er fjernet fra filen.

## Udvikling

```sh
pip install -r requirements_test.txt
pytest -q
ruff check custom_components tests
```

Al logik ligger i `logic.py` som rene funktioner med tests.
API-klienten ligger i `api.py`.
