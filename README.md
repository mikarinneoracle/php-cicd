# PHP, MySQL ja jaetut sessiot OCI:ssa

PHP-demo palauttaa palvelleen kontin nimen, selaimen sessiolaskurin ja MySQL:n yhteisen käyntilaskurin. Valkey säilyttää PHP-session. `/live` tarkistaa PHP:n ja `/ready` tarkistaa MySQL-taulun sekä Valkey-yhteyden. Demo ei tallenna käyttäjätietoja.

## Testaa paikallisesti

Tarvitset Dockerin, Compose v2:n, curlin ja jq:n.

```sh
bash scripts/build.sh test
```

Testi käynnistää kaksi PHP-konttia, MySQL 8.4:n ja Valkey 8.1:n. Se tekee pyynnön konttiin A, pysäyttää sen ja tekee seuraavan pyynnön konttiin B samalla evästeellä. Odotettu tulos on eri konttitunnus, session laskuri 1 → 2 ja MySQL-laskurin kasvu yhdellä. Testi käyttää omaa Compose-projektia, vapaita paikallisia portteja ja purkaa testikontit lopuksi. Composen salasanat on tarkoitettu paikalliseen testiin.

Jos haluat jättää demon käyntiin selainta varten, aja `docker build -t php-cicd:local .` ja `docker compose up -d`. Näet selaimelle avattavat osoitteet komennoilla `docker compose port app-a 80` ja `docker compose port app-b 80`.

## GitHub Actions

- **Build PHP image** testaa pull requestit ilman OCI-tunnuksia. `main`-haarassa se testaa ja työntää saman Linux/AMD64-imagen yksityiseen OCIR-repositorioon. Tagina on commitin SHA. Jobin yhteenvedossa näkyy digest.
- **OCI infrastructure** käynnistetään käsin `main`-haarasta. `plan` laskee muutokset. `apply` laskee uuden planin ja ajaa sen. Julkisessa Actions-lokissa näkyvät vain muutosten määrät ja yleinen virheilmoitus. Tarkan planin voi ajaa yksityisesti paikalliselta koneelta samaa statea vasten.

Luo GitHubiin environmentit `oci-infra` ja `ocir`. Rajaa molempien deployment branchiksi `main`. Rajaa OCI-avaimen ja OCIR-tokenin IAM-oikeudet niiden tehtäviin. Julkisen lähdekoodirepon fork-PR:t käyttävät vain testijobia.

| Environment | Secret | Arvo |
| --- | --- | --- |
| Molemmat | `OCI_REGION` | `eu-frankfurt-1` |
| `oci-infra` | `OCI_COMPARTMENT_OCID` | Kompartmentin OCID OCI Consolesta |
| `oci-infra` | `OCI_CLI_CONFIG` | Yksi API-avainprofiili tiedostosta `~/.oci/config` |
| `oci-infra` | `OCI_API_PRIVATE_KEY` | Valitun profiilin API signing key PEM-tiedoston sisältö |
| `oci-infra` | `OCI_NAMESPACE` | Tenancyn Object Storage -namespace |
| `oci-infra` | `OCI_STATE_BUCKET` | Frankfurtissa sijaitseva yksityinen state-bucket |
| `oci-infra` | `MYSQL_ADMIN_PASSWORD` | MySQL:n vahva 8–32 merkin admin-salasana |
| `oci-infra` | `CACHE_PASSWORD` | Generoitu vähintään 24 merkin Valkey-salasana |
| `oci-infra` | `MYSQL_CERTIFICATE_OCID` | Valinnainen OCI Certificates -varmenteen OCID |
| `ocir` | `OCIR_USERNAME` | Koko OCIR-login, joka alkaa namespacella, esim. `namespace/domain/user` |
| `ocir` | `OCIR_AUTH_TOKEN` | OCI:n auth token Dockerin kirjautumiseen |

Profiilin nimi on oletuksena `DEFAULT`. Jos käytät nimettyä profiilia, aseta environment variable `OCI_CONFIG_PROFILE`. Jos vaihdat OCIR-repositorion nimen oletuksesta `php-cicd`, aseta `OCIR_REPOSITORY` molempiin environmenteihin. GH CLI:llä voit syöttää tiedoston sisällön suoraan standard inputista. Korvaa esimerkin PEM-polku valitun profiilin `key_file`-polulla. Jos configissa on useita profiileja, poimi vain tähän käyttöön tarkoitettu profiili.

```sh
gh secret set OCI_CLI_CONFIG --env oci-infra < ~/.oci/config
gh secret set OCI_API_PRIVATE_KEY --env oci-infra < ~/.oci/php-cicd-api-key.pem
```

Infraskripti käyttää secreteistä valitun profiilin käyttäjä- ja tenancy-OCID:ta sekä fingerprintiä. PEM kirjoitetaan vain tilapäiseen hakemistoon. CI käyttää `OCI_REGION`-secretiä ja erikseen annettua PEM:iä. Paikallinen ajo tukee `~/.oci/config`-tiedostoa suoraan. Käytä API-avainprofiilia, jonka PEM ei vaadi passphrasea.

## OCI-ympäristö

Luo tai valitse yksityinen Object Storage -bucket Frankfurtista statea varten ennen ensimmäistä plania. Ota bucketissa versionointi käyttöön ja rajaa pääsy infraidentiteetille. State voi sisältää tietokannan admin-salasanan. Terraform lukitsee staten bucketissa. Pidä sama bucket ja avain myös Bitbucketiin siirryttäessä.

Terraform määrittelee seuraavat resurssit.

- VCN, yksityiset sovellus-, MySQL- ja Valkey-subnetit, NAT-reitti OCIR:lle sekä subnet ja NSG myöhempää julkista Load Balanceria varten.
- Yhden MySQL `MySQL.2` -DB Systemin, 64 GB tallennustilaa, seitsemän päivän automaattiset varmuuskopiot ja yksityinen endpoint. MySQL on tässä demoasetuksessa standalone.
- Yksityisen OCI Cache Valkey 8.1 -klusterin, primaryn ja yhden replikan, 2 GB per node sekä salasanalla suojatun oletuskäyttäjän.
- Yksityisen OCI Container Registry -repositorion.

Ensimmäinen infra-apply luo myös OCIR-repositorion. Jos build käynnistyy ennen sitä, aja **Build PHP image** uudelleen applyn jälkeen. Ennen applyta varmista palveluiden OCI-hinta ja käytettävissä olevat kiintiöt kohdekompartmentissa. Paikallista plania varten aseta samat infra-arvot ympäristömuuttujiin kuin workflow määrittelee, ja aja:

```sh
bash scripts/infra.sh plan
bash scripts/infra.sh output
```

`output` näyttää subnetit, NSG:t ja endpointit kun infra on luotu. Älä julkaise outputia, Terraform-statea tai plan-tiedostoa.

## Sovelluksen kytkeminen Container Instancesiin

1. Aja [db/schema.sql](db/schema.sql) MySQL:ään VCN:stä tai hyväksytyn yksityisen yhteyden kautta. Sijoita tilapäinen hallinta-asiakas app-subnetiin ja liitä se app-NSG:hen tai salli sille vastaava rajattu MySQL-yhteys. Käytä admin-tunnusta skeeman luontiin ja erillistä sovellustunnusta ajonaikana. Luo esim. `'php_cicd'@'%'` vahvalla salasanalla ja myönnä sille `SELECT, UPDATE ON php_cicd.counters`. MySQL-subnetin security list sallii portin 3306 vain app-subnetistä.
2. Luo instanssit yksityiseen app-subnetiin app-NSG:llä ja käytä OCIR-imagea muodossa `eu-frankfurt-1.ocir.io/<namespace>/php-cicd@sha256:<digest>`. Anna Container Instancelle lukuoikeus yksityiseen OCIR-repositorioon. Käytä ajonaikaisille salasanoille rajattua salaisuuksien toimitustapaa. Älä lisää niitä imageen tai versionhallintaan.
3. Aseta `DB_HOST` Terraformin `mysql_host`-arvoon tai MySQL:n varmenteen mukaiseen yksityiseen nimeen. Aseta `DB_USER=php_cicd`, `DB_PASSWORD` ja `DB_CA_FILE`. Anna sovellukselle CA-ketju config-file-volumella. PHP tarkistaa MySQL:n varmenteen ja palvelinnimen. Jos käytät OCI Certificates -varmennetta, valitse varmenteeseen sama DNS-nimi, jota käytät `DB_HOST`:issa. Aseta lisäksi `CACHE_HOST` Terraformin `cache_host`-arvoon ja `CACHE_PASSWORD` samaksi kuin infrassa. TLS ja Secure-sessioneväste ovat oletuksena käytössä.
4. Liitä instanssit HTTPS Load Balancerin backend setiin portissa 80. Käytä LB-subnetiä ja LB-NSG:tä, lisää LB-NSG:hen HTTPS ingress halutuille asiakkaille ja aseta HTTP health check polkuun `/ready`. Kun vaihdat imagea, lisää uusi backend, odota `OK`-tilaa ja poista vanha liikenteestä drain-vaiheen kautta. Tarkista selaimella tai samalla curl cookie jarilla, että sessiolaskuri jatkuu vanhojen backendien poistuttua.

Build-workflow tuottaa imagen. Container Instances ja Load Balancer sekä varsinainen rolling deploy tehdään erikseen yllä olevilla asetuksilla.

## Bitbucket

Marketplace-action on kätevä yksittäisille OCI CLI -komennoille. Tässä Docker tekee buildin ja OCIR-julkaisun, Terraform tekee infrastruktuurin, ja Bash-skriptit sopivat kummankin CI:n ajettaviksi. Käytä Bitbucketissa Linux/AMD64-runneria, jolla on Docker, Compose v2 ja pääsy Compose-palveluiden paikallisiin portteihin, sekä Terraform 1.15.8:aa infra-ajossa. Tallenna vastaavat arvot secured deployment variables -asetuksiksi. Aja luotetun haaran samalla stepillä `bash scripts/build.sh test` ja sen jälkeen `IMAGE_TAG="$BITBUCKET_COMMIT" bash scripts/build.sh publish`. Infran käsin käynnistettävä pipeline käyttää `bash scripts/infra.sh plan` tai `bash scripts/infra.sh apply` samalla OCI-statella.

[OCIR Docker-kirjautuminen](https://docs.oracle.com/en-us/iaas/Content/Registry/Tasks/registrypushingimagesusingthedockercli.htm) · [OCI Cache -yhteys](https://docs.oracle.com/en-us/iaas/Content/ocicache/connecttocluster.htm) · [Terraformin OCI-backend](https://developer.hashicorp.com/terraform/language/backend/oci) · [Bitbucketin muuttujat ja salaisuudet](https://support.atlassian.com/bitbucket-cloud/docs/variables-and-secrets/)
