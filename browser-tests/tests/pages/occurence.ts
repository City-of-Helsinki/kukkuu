import { screen } from "@testing-library/testcafe";
import { envUrl } from "../utils/settings";
import { Selector } from "testcafe";
import selectAutocompleteOption from "../utils/selectAutocompleteOption";

export const occurence = {
  name: `Test event occurence ${new Date().toUTCString()}`,
  shortDescription: "occurence for testing",
  description: "occurence for testing",
  capacity: "10",
};

export const occurenceAdd = {
  saveButton: screen.getByRole("button", {
    name: /Tallenna ja poistu|^Save$/i,
  }),
  nowLink: Selector("a").withText(/Nyt|Now/i),
  date: Selector("p").withText(/Pvm:|Date:/i),
  event: Selector(".field-event .select2-selection"),
  venue: Selector(".field-venue .select2-selection"),
  capacityOverride: screen.getByLabelText("Capacity override:"),
};

export const route = (eventName: string) =>
  `${envUrl()}/admin/events/occurrence/?q=${encodeURIComponent(eventName)}`;
export const routeAdd = () => `${envUrl()}/admin/events/occurrence/add`;

export const fillFormAdd = async (
  t: TestController,
  eventName: string,
  venueName: string
) => {
  const today = new Date();

  await t
    .typeText(
      occurenceAdd.date,
      `${today.getFullYear() + 1}-${today.getMonth()}-${today.getDate()}`
    )
    .click(occurenceAdd.nowLink);

  await selectAutocompleteOption(t, occurenceAdd.event, eventName);
  await selectAutocompleteOption(t, occurenceAdd.venue, venueName);

  await t.typeText(occurenceAdd.capacityOverride, occurence.capacity);
};

export const createNew = async (
  t: TestController,
  eventName: string,
  venueName: string
) => {
  await t.navigateTo(routeAdd());

  await fillFormAdd(t, eventName, venueName);

  await t.click(occurenceAdd.saveButton);
};
