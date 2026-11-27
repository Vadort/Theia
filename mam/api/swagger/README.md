# Swagger UI (fichiers tiers)

`swagger-ui-bundle.js`, `swagger-ui.css`, `LICENSE` et `NOTICE` proviennent du paquet npm
**swagger-ui-dist 5.17.14** (licence Apache-2.0), sans modification. Intégrité vérifiée à l'import :
`sha512-CVbSfaLpstV65OnSjbXfVd6Sta3q3F7Cj/yYuvHMp1P90LztOLs6PfUnKEVAeiIVQt9u2SaPwv0LiH/OyMjHRw==`
(champ `dist.integrity` du registre npm).

`mam-docs.js` et `mam-docs.css` sont propres à Theia (initialisation et bandeau).

Mise à jour : télécharger `https://registry.npmjs.org/swagger-ui-dist/-/swagger-ui-dist-<version>.tgz`, vérifier son
`dist.integrity`, remplacer les quatre fichiers, puis mettre à jour `SWAGGER_UI_VERSION` (mam/api/openapi.py) et ce
fichier.
