"""Exercise the real preview and confirmation using the same synthetic files."""


def confirm_upload(client, url, *, files):
    preview = client.post(url, files=files)
    if preview.status_code != 200 or not preview.json().get('confirmation'):
        return preview
    return client.post(url, files=files,
                       data={'trusted_source': 'true', 'confirmation': preview.json()['confirmation']})
