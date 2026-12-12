# gladys-aquarea-mqtt-bridge

*English: [README.md](README.md)*

Lire et piloter une pompe à chaleur **Panasonic Aquarea** depuis **Gladys Assistant**, via MQTT.

Le pont interroge le cloud Aquarea Smart Cloud, publie l'état de la pompe à chaleur sur des topics MQTT utilisables par l'intégration MQTT native de Gladys, et renvoie à la pompe les commandes données depuis Gladys.

> **Projet non officiel.** Sans lien avec Panasonic ni Gladys, et non approuvé par eux. Il dépend du cloud de Panasonic et d'une bibliothèque cliente non officielle : il peut cesser de fonctionner sans préavis. À utiliser à vos risques : il envoie de vraies commandes à une vraie pompe à chaleur.

## Ce que vous obtenez

![Tableau de bord Gladys avec les widgets de la pompe à chaleur](docs/images/gladys-dashboard.png)

*Un tableau de bord Gladys construit à partir des topics du pont (les libellés sont ceux que vous donnez à vos fonctionnalités).*

- Lecture : température extérieure, pression d'eau, températures et consignes du chauffage et du ballon, états marche/arrêt, mode, préréglages Eco/Confort, mode silencieux, turbo, vacances, forçages, dégivrage, erreurs, énergie (jour / mois / 12 mois, avec coût).
- Pilotage (depuis Gladys) : marche/arrêt du chauffage, marche/arrêt du ballon, consigne du chauffage, consigne du ballon, préréglage Eco, préréglage Confort.
- Sécurité : le pilotage est **désactivé par défaut** (les commandes sont seulement journalisées), les consignes sont bornées, une consigne est refusée si l'appareil concerné est éteint, les messages MQTT conservés (retain) sont ignorés, et une commande n'est jamais rejouée.

## Limites

- **Cloud uniquement.** Tout passe par le cloud de Panasonic : une connexion internet et votre compte Panasonic sont nécessaires. Un mode entièrement local (par exemple via une passerelle de type HeishaMon) est envisagé, mais la compatibilité avec chaque adaptateur n'est pas confirmée et rien n'est promis.
- Développé et testé sur une WH-WXG09ME8 avec un adaptateur CZ-TAW1B, une zone de chauffage et un ballon. D'autres modèles peuvent différer.
- Panasonic ne fournit pas par le cloud la fréquence du compresseur, le débit ni les températures de départ et de retour.

## Prérequis

- Docker (avec Docker Compose) sur une machine qui tourne en permanence.
- Un broker MQTT joignable par Gladys et par le pont.
- Gladys Assistant avec l'intégration MQTT activée.
- Un compte Panasonic Comfort Cloud / Aquarea Smart Cloud avec votre pompe à chaleur enregistrée.

## Démarrage rapide

1. Clonez ce dépôt et ouvrez le dossier.
2. Copiez `.env.example` en `.env` et renseignez au minimum `AQUAREA_USERNAME`, `AQUAREA_PASSWORD` et `MQTT_HOST`. Ne versionnez jamais `.env`.
3. Copiez `docker-compose.example.yml` en `docker-compose.yml` et adaptez-le si besoin.
4. Lancez : `docker compose up -d --build`.
5. À la première connexion, Panasonic demande un **code de confirmation** (SMS ou application d'authentification). Suivez les journaux (`docker logs -f aquarea-mqtt-bridge`), puis donnez le code :

   ```
   docker exec aquarea-mqtt-bridge sh -c 'echo 123456 > /data/mfa_code'
   ```

   Le jeton de renouvellement est ensuite conservé dans le volume `/data` : le code n'est plus redemandé.
6. Vérifiez que les topics apparaissent (par exemple avec MQTT Explorer) : `aquarea/<id appareil>/...`.

## Configuration

Tous les réglages sont des variables d'environnement (voir `.env.example`).

| Variable | Défaut | Rôle |
|---|---|---|
| `AQUAREA_USERNAME`, `AQUAREA_PASSWORD` | – | Compte Panasonic (obligatoire) |
| `MQTT_HOST`, `MQTT_PORT` | `mosquitto`, `1883` | Broker |
| `MQTT_USERNAME`, `MQTT_PASSWORD` | – | Identifiants du broker, s'il y en a |
| `MQTT_TOPIC_PREFIX` | `aquarea` | Racine des topics publiés |
| `POLL_INTERVAL_SECONDS` | `60` | Période de lecture |
| `AQUAREA_LANGUAGE` | `en` | Langue des textes affichés dans les tableaux de bord (`en` ou `fr`) |
| `AQUAREA_COST_DIVISOR` | `1` | Nombre par lequel les coûts publiés sont divisés. Les coûts sont dans l'unité du tarif saisi dans l'application Panasonic : avec un tarif en centimes, mettez `100` pour obtenir des francs / euros (4 décimales conservées). Les topics du tarif ne sont pas convertis |
| `AQUAREA_HOURLY_ENERGY` | `true` | Publie la consommation et le coût de la dernière heure terminée (`energy_hour/…`). `false` pour désactiver. La dernière heure publiée est gardée dans `AQUAREA_HOUR_STATE_FILE` (`/data/last_hour`) pour qu'un redémarrage ne la publie jamais deux fois |
| `AQUAREA_CONTROL_ENABLED` | `false` | `true` pour envoyer réellement les commandes |
| `AQUAREA_CONTROL_ALLOWED` | les six | Liste des commandes autorisées, séparées par des virgules |
| `AQUAREA_HEAT_SETPOINT_MIN`, `_MAX` | non définies | Plage de la consigne du chauffage. **Obligatoires** pour piloter cette consigne |
| `GLADYS_COMMAND_DEVICE_ID` | – | Identifiant externe de l'appareil Gladys (vide = mode découverte) |
| `GLADYS_COMMAND_FEATURES` | – | `commande=identifiant_fonction,...` (voir ci-dessous) |
| `HEATING_ZONE_ID` | `1` | Zone de chauffage pilotée |
| `AQUAREA_IP_FAMILY` | `prefer6` | `prefer6`, `auto`, `4` ou `6` |
| `AQUAREA_TOKEN_FILE`, `AQUAREA_MFA_CODE_FILE` | `/data/...` | Fichiers du jeton et du code |
| `TZ` | UTC | Fuseau horaire (jour et mois des consommations) |
| `LOG_LEVEL`, `AQUAREA_LIB_LOG_LEVEL` | `INFO`, – | Journalisation |

D'autres variables de réglage (regroupement des commandes, relectures de confirmation, pauses de connexion) sont décrites en tête de `aquarea_mqtt_bridge.py`.

## Configurer Gladys

1. Dans Gladys, créez un appareil avec l'intégration MQTT (un appareil *virtuel*).
2. Pour chaque valeur voulue, ajoutez une fonctionnalité et mettez son **topic MQTT personnalisé** sur le topic correspondant du tableau ci-dessous. Les noms, catégories et unités sont libres. Pour une valeur en lecture seule, répondez « oui » à « Est-ce un capteur ? ».
3. Pour une **commande**, ajoutez une fonctionnalité modifiable (« Est-ce un capteur ? » : non). Gladys envoie alors ses ordres sur `gladys/device/<id appareil>/feature/<id fonction>/state`.
4. Démarrez le pont sans `GLADYS_COMMAND_DEVICE_ID` ni `GLADYS_COMMAND_FEATURES` : il journalise des lignes `[DISCOVERY]` qui montrent les vrais identifiants quand vous agissez sur un contrôle Gladys. Renseignez ensuite :

   ```
   GLADYS_COMMAND_DEVICE_ID=mqtt:mon-appareil-xxxx
   GLADYS_COMMAND_FEATURES=heating_on=mqtt:heating-on-abcd,tank_on=...,heating_setpoint=...,tank_setpoint=...,preset_eco=...,preset_comfort=...
   ```
5. Testez d'abord avec `AQUAREA_CONTROL_ENABLED=false` : chaque ordre reçoit la réponse `simulated` sur `aquarea/<id>/last_command`. Passez à `true` une fois satisfait.

Les valeurs binaires sont publiées en `1` / `0`. Les indicateurs en lecture seule existent aussi sous forme de textes « Oui / Non » (`*_text`), car Gladys affiche un binaire en lecture seule à 0 comme un badge rouge « inactif ».

### Topics

Tous les topics sont sous `aquarea/<id appareil>/` (conservés par le broker, sauf `energy_hour/…`). Unité : °C sauf mention.

| Topic | Signification | Modifiable depuis Gladys |
|---|---|---|
| `outdoor_temperature`, `water_pressure_bar` | Température extérieure, pression du circuit | – |
| `heating_temperature`, `heating_setpoint` | Température mesurée et consigne du chauffage | consigne : commande `heating_setpoint` |
| `heating_on` | Chauffage en marche (1) / arrêt (0) | commande `heating_on` |
| `tank_temperature`, `tank_setpoint`, `tank_setpoint_min`, `tank_setpoint_max` | Température du ballon, consigne et ses bornes | consigne : commande `tank_setpoint` |
| `tank_on`, `tank_state` | Ballon en marche / arrêt | commande `tank_on` |
| `preset_eco`, `preset_comfort`, `special_mode` | Préréglages (exclusifs) | commandes `preset_eco`, `preset_comfort` |
| `unit_on`, `mode`, `current_action`, `pump_duty`, `direction` | État général | – |
| `quiet_mode`, `powerful_minutes` | Niveau du mode silencieux, durée du turbo | – |
| `holiday_mode`, `tank_forced`, `heater_forced`, `defrost` (+ `*_text`) | États spéciaux | – |
| `error_active` (+ `error_active_text`), `error_code`, `error_message`, `error_since`, `error_summary` | Erreur, sur une seule ligne dans `error_summary` | – |
| `energy_day/…`, `energy_month/…`, `energy_12_months/…`, `energy_previous_month/…` | `heat`, `cool`, `tank`, `total` (kWh) et `total_cost` (unité de votre tarif Panasonic, centimes si vous avez saisi des centimes ; voir `AQUAREA_COST_DIVISOR`) | – |
| `energy_monthly`, `energy_tariff/…` | Détail mensuel (JSON), tarif saisi dans l'application Panasonic | – |
| `energy_hour/…` | Dernière heure **terminée** : `heat`, `cool`, `tank`, `total` (kWh) et `heat_cost`, `cool_cost`, `tank_cost`, `total_cost` (divisés par `AQUAREA_COST_DIVISOR`), `period` (texte, p. ex. `2026-12-12 03:00-04:00`). Publié environ 5 minutes après chaque heure pleine, **non conservé** par le broker (une valeur conservée serait enregistrée une seconde fois par Gladys après un redémarrage). Dans Gladys, la valeur de l'heure 03:00-04:00 est enregistrée vers 04:05 : un graphique groupé par heure avec la fonction **somme** la montre dans la barre de 04:00 | – |
| `last_command` | Résultat de la dernière commande (JSON) | – |
| `configuration`, `weekly_timer`, `raw`, `state` | Diagnostic (JSON) | – |
| `bridge/status`, `bridge/state` | État de connexion du pont | – |

Résultats d'une commande : `ok`, `ok_not_confirmed`, `already_in_state`, `refused`, `simulated`, `error`.

### Mise à jour depuis la 1.x

La version 2.0.0 renomme les topics et les commandes en anglais. Exemples ancien → nouveau : `chauffage_marche_arret` → `heating_on`, `chauffage_consigne` → `heating_setpoint`, `ballon_marche_arret` → `tank_on`, `ballon_ecs_consigne` → `tank_setpoint`, `mode_eco` → `preset_eco`, `mode_confort` → `preset_comfort`, `derniere_commande` → `last_command`, `en_erreur` → `error_active`. Voir [CHANGELOG.md](CHANGELOG.md). Après la mise à jour, modifiez les topics personnalisés de vos fonctionnalités Gladys et les clés de `GLADYS_COMMAND_FEATURES`.

## Dépannage

- **Code de confirmation demandé.** Normal à la première connexion. Voir l'étape 5 du démarrage rapide.
- **Erreur HTTP 403 à la connexion.** Panasonic peut refuser votre adresse IPv4 publique. Gardez `AQUAREA_IP_FAMILY=prefer6` et vérifiez que le conteneur voit l'IPv6 de la machine (`network_mode: host`).
- **Mot de passe refusé.** Le pont attend au moins une heure avant de réessayer, car chaque tentative par mot de passe peut compter pour un blocage temporaire. Vérifiez vos identifiants.
- **Un contrôle de Gladys revient en arrière.** Normal pendant environ 20 secondes : le cloud de Panasonic met ce temps à refléter une commande. Une consigne est aussi refusée si l'appareil concerné est éteint ; consultez `last_command`.
- **Plus de détails.** Mettez `AQUAREA_LIB_LOG_LEVEL=DEBUG` (ni mot de passe ni jeton ne sont journalisés).

## Sécurité

- Gardez votre mot de passe Panasonic dans `.env`, jamais dans un fichier versionné. Le jeton de renouvellement est stocké avec des droits réservés à son propriétaire, dans le volume `/data`.
- Un broker MQTT anonyme permet à n'importe quel appareil du réseau de publier des commandes. Activez l'authentification du broker (`MQTT_USERNAME` / `MQTT_PASSWORD`) dès que le pilotage est actif.

## Développement

```
pip install -r requirements.txt pytest
python -m pytest tests
```

## Licence

[MIT](LICENSE). Construit sur [aioaquarea-ng](https://pypi.org/project/aioaquarea-ng/), un client Python non officiel pour Panasonic Aquarea Smart Cloud.
